from fastapi import APIRouter, Depends, UploadFile, File, BackgroundTasks, HTTPException
from sqlalchemy.orm import Session
from typing import List

from backend.core.database import get_db
from backend.core.deps import get_current_active_user, get_current_admin_user
from backend.core.cache import CacheService
from backend.models.user import User
from backend.models.document import Document, DocumentStatus
from backend.tasks.document_tasks import _process_document_impl
import os
import uuid
import shutil

router = APIRouter()

@router.post("/upload")
def upload_document(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    chunk_size: int = 1000,
    chunk_overlap: int = 200,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    # Only admins can upload documents
    file_extension = file.filename.split('.')[-1].lower()
    if file_extension not in ["pdf", "docx", "txt", "md"]:
        raise HTTPException(status_code=400, detail="Unsupported file format")
    
    # Save file to temporary location directly via stream to save memory
    upload_dir = "backend/uploads"
    os.makedirs(upload_dir, exist_ok=True)
    temp_filename = f"{uuid.uuid4()}.{file_extension}"
    temp_filepath = os.path.join(upload_dir, temp_filename)
    
    with open(temp_filepath, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)
    
    # Create DB entry
    db_doc = Document(
        filename=file.filename,
        file_type=file_extension,
        status=DocumentStatus.UPLOADED,
        uploaded_by=current_user.id
    )
    db.add(db_doc)
    db.commit()
    db.refresh(db_doc)
    
    # Use FastAPI BackgroundTasks instead of Celery to avoid spawning a second process.
    # This saves ~250MB of RAM — critical for Render's 512MB free tier.
    # Call _process_document_impl directly (not the Celery-wrapped version)
    # Pass None as 'self' since it's not running as a bound Celery task.
    background_tasks.add_task(
        _process_document_impl, 
        None, 
        db_doc.id, 
        temp_filepath, 
        file_extension, 
        chunk_size, 
        chunk_overlap
    )
    
    # Invalidate document list cache
    CacheService.delete("documents_list")
    
    return {
        "message": "Document uploaded successfully and is being processed", 
        "document_id": db_doc.id,
        "task_id": f"bg-{db_doc.id}"
    }

@router.get("/tasks/{task_id}")
def get_task_status(task_id: str, current_user: User = Depends(get_current_admin_user)):
    # With BackgroundTasks, we don't have Celery task tracking.
    # The frontend polls the document status directly instead.
    return {
        "task_id": task_id,
        "status": "PROCESSING",
        "result": None
    }

@router.get("/")
def get_documents(db: Session = Depends(get_db), current_user: User = Depends(get_current_admin_user)):
    cached_docs = CacheService.get("documents_list")
    if cached_docs:
        return cached_docs
        
    docs = db.query(Document).order_by(Document.created_at.desc()).all()
    results = [{"id": d.id, "filename": d.filename, "status": d.status.value, "created_at": d.created_at.isoformat() if d.created_at else None} for d in docs]
    
    # Cache for 5 minutes
    CacheService.set("documents_list", results, expire=300)
    
    return results

@router.delete("/{document_id}")
def delete_document(document_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_admin_user)):
    doc = db.query(Document).filter(Document.id == document_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
        
    db.delete(doc)
    db.commit()
    
    # Invalidate document list cache
    CacheService.delete("documents_list")
    
    return {"message": "Document deleted successfully"}
