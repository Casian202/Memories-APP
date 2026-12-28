"""
Music track model for the music library.
"""
from sqlalchemy import Column, Integer, String, Float, DateTime
from datetime import datetime

from app.database import Base


class MusicTrack(Base):
    """MusicTrack model for locally stored music files (uploaded or fetched online)."""
    __tablename__ = "music_tracks"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(255), nullable=False)
    artist = Column(String(255), nullable=True)
    filename = Column(String(255), nullable=False)
    file_path = Column(String(500), nullable=False)
    duration_s = Column(Float, nullable=True)  # optional, can be filled from metadata
    source = Column(String(20), default="local")  # "local" or "online"
    source_url = Column(String(500), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f"<MusicTrack(id={self.id}, title='{self.title}', source='{self.source}')>"
