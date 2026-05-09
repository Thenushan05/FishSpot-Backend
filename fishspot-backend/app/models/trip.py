from sqlalchemy import Column, Integer, String, ForeignKey, DateTime
from sqlalchemy.orm import relationship
import datetime

from app.db.base import Base


class Trip(Base):
    __tablename__ = "trips"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    name = Column(String, nullable=False)
    port = Column(String, nullable=True)
    start = Column(DateTime, default=datetime.datetime.utcnow)
    end = Column(DateTime, nullable=True)

    user = relationship("User", backref="trips")
