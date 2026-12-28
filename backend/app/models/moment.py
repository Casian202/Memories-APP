"""
Moment model for auto-generated video montages.
"""
from sqlalchemy import Column, Integer, String, Text, DateTime, ForeignKey
from sqlalchemy.orm import relationship
from datetime import datetime

from app.database import Base


class Moment(Base):
    """Moment model for video montages generated from event photos/videos."""
    __tablename__ = "moments"

    id = Column(Integer, primary_key=True, index=True)
    event_id = Column(Integer, ForeignKey("events.id", ondelete="CASCADE"), nullable=True)
    event_ids = Column(Text, nullable=True)  # JSON list of event ids (multi-select)
    title = Column(String(255), nullable=True)
    config = Column(Text, nullable=True)  # JSON: mode, music_track_id, title, duration_s, vertical
    status = Column(String(20), default="pending")  # pending, rendering, done, error
    progress = Column(Integer, default=0)  # 0-100
    output_path = Column(String(500), nullable=True)
    error_message = Column(Text, nullable=True)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    deleted_at = Column(DateTime, nullable=True)  # soft delete: trash, not destroyed

    # Relationships
    event = relationship("Event", foreign_keys=[event_id])
    creator = relationship("User", foreign_keys=[created_by])

    def __repr__(self):
        return f"<Moment(id={self.id}, status='{self.status}', progress={self.progress})>"