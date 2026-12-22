"""
SQLAlchemy Database Models
==========================
Normalized schema for Garmin training data (Activities, Running, Strength,
Exercises, Metadata, Progression tracking, and Sync Logs).
Compatible with SQLite, PostgreSQL, and Supabase.
"""

from datetime import date, datetime
from typing import List, Optional
from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Activity(Base):
    """Core activity table for all Garmin synchronized workouts."""
    __tablename__ = "activities"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    garmin_activity_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True, nullable=False)
    activity_name: Mapped[str] = mapped_column(String(255), nullable=False)  # Clean display name (e.g. "Chest & Triceps")
    original_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)  # Raw name as typed in Garmin (e.g. "Pecho + triceps")
    workout_split: Mapped[Optional[str]] = mapped_column(String(30), index=True, nullable=True)  # chest, legs, back, glutes, shoulders, upper, recovery, run, walk
    activity_type: Mapped[str] = mapped_column(String(50), index=True, nullable=False)  # RUNNING, STRENGTH_TRAINING, OTHER
    raw_type_key: Mapped[str] = mapped_column(String(50), nullable=True)  # e.g. 'running', 'strength_training'
    start_time_local: Mapped[datetime] = mapped_column(DateTime, index=True, nullable=False)
    start_time_gmt: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    duration_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    elapsed_duration_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    moving_duration_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    calories: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    average_hr: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    max_hr: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Garmin's own effort metrics (personalized by the watch)
    aerobic_te: Mapped[Optional[float]] = mapped_column(Float, nullable=True)     # Training Effect 0-5
    anaerobic_te: Mapped[Optional[float]] = mapped_column(Float, nullable=True)   # Training Effect 0-5
    training_load: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # Garmin "activity training load"
    metrics_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # extra Garmin metrics (HR zones, label, RPE...)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Relationships
    running: Mapped[Optional["RunningActivity"]] = relationship("RunningActivity", back_populates="activity", uselist=False, cascade="all, delete-orphan", lazy="joined")
    strength: Mapped[Optional["StrengthWorkout"]] = relationship("StrengthWorkout", back_populates="activity", uselist=False, cascade="all, delete-orphan", lazy="joined")


class RunningActivity(Base):
    """Running-specific metrics."""
    __tablename__ = "running_activities"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    activity_id: Mapped[int] = mapped_column(Integer, ForeignKey("activities.id", ondelete="CASCADE"), unique=True, nullable=False)
    distance_meters: Mapped[float] = mapped_column(Float, default=0.0)
    average_speed_mps: Mapped[float] = mapped_column(Float, default=0.0)
    max_speed_mps: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    average_pace_sec_km: Mapped[float] = mapped_column(Float, default=0.0)
    elevation_gain: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    elevation_loss: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    avg_cadence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    avg_stride_length: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    activity: Mapped["Activity"] = relationship("Activity", back_populates="running")
    splits: Mapped[List["RunningSplit"]] = relationship("RunningSplit", back_populates="running_activity", cascade="all, delete-orphan", order_by="RunningSplit.lap_index")


class RunningSplit(Base):
    """Individual laps or kilometer splits."""
    __tablename__ = "running_splits"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    running_activity_id: Mapped[int] = mapped_column(Integer, ForeignKey("running_activities.id", ondelete="CASCADE"), nullable=False, index=True)
    lap_index: Mapped[int] = mapped_column(Integer, nullable=False)
    distance_meters: Mapped[float] = mapped_column(Float, default=1000.0)
    duration_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    pace_sec_km: Mapped[float] = mapped_column(Float, default=0.0)
    average_hr: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    max_hr: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    calories: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    elevation_gain: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    elevation_loss: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    running_activity: Mapped["RunningActivity"] = relationship("RunningActivity", back_populates="splits")


class Exercise(Base):
    """Master catalog of exercises."""
    __tablename__ = "exercises"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, index=True, nullable=False)  # Raw key, e.g. BARBELL_BENCH_PRESS
    display_name: Mapped[str] = mapped_column(String(150), nullable=False)  # User readable name, e.g. Barbell Bench Press
    default_category: Mapped[str] = mapped_column(String(100), nullable=False, default="OTHER")
    image_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

    metadata_info: Mapped[Optional["ExerciseMetadata"]] = relationship("ExerciseMetadata", back_populates="exercise", uselist=False, cascade="all, delete-orphan", lazy="joined")
    session_instances: Mapped[List["StrengthExercise"]] = relationship("StrengthExercise", back_populates="exercise")


class ExerciseMetadata(Base):
    """User-configurable category and muscle group configuration."""
    __tablename__ = "exercise_metadata"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    exercise_id: Mapped[int] = mapped_column(Integer, ForeignKey("exercises.id", ondelete="CASCADE"), unique=True, nullable=False)
    muscle_group: Mapped[str] = mapped_column(String(50), default="Otros", nullable=False)  # Pecho, Espalda, Pierna, Bíceps, Tríceps, Hombro, Abdomen, Otros
    image_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    exercise: Mapped["Exercise"] = relationship("Exercise", back_populates="metadata_info")


class StrengthWorkout(Base):
    """Strength training workout session summary."""
    __tablename__ = "strength_workouts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    activity_id: Mapped[int] = mapped_column(Integer, ForeignKey("activities.id", ondelete="CASCADE"), unique=True, nullable=False)
    total_volume_kg: Mapped[float] = mapped_column(Float, default=0.0)
    total_sets_count: Mapped[int] = mapped_column(Integer, default=0)
    exercise_count: Mapped[int] = mapped_column(Integer, default=0)
    active_duration_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    rest_duration_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    activity: Mapped["Activity"] = relationship("Activity", back_populates="strength")
    exercises: Mapped[List["StrengthExercise"]] = relationship("StrengthExercise", back_populates="workout", cascade="all, delete-orphan", order_by="StrengthExercise.order_in_workout")


class StrengthExercise(Base):
    """A specific exercise performed within a strength workout session."""
    __tablename__ = "strength_exercises"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workout_id: Mapped[int] = mapped_column(Integer, ForeignKey("strength_workouts.id", ondelete="CASCADE"), nullable=False, index=True)
    exercise_id: Mapped[int] = mapped_column(Integer, ForeignKey("exercises.id"), nullable=False, index=True)
    order_in_workout: Mapped[int] = mapped_column(Integer, default=1)
    total_volume_kg: Mapped[float] = mapped_column(Float, default=0.0)
    best_weight_kg: Mapped[float] = mapped_column(Float, default=0.0)
    max_reps: Mapped[int] = mapped_column(Integer, default=0)
    total_active_sets: Mapped[int] = mapped_column(Integer, default=0)

    workout: Mapped["StrengthWorkout"] = relationship("StrengthWorkout", back_populates="exercises")
    exercise: Mapped["Exercise"] = relationship("Exercise", back_populates="session_instances", lazy="joined")
    sets: Mapped[List["ExerciseSet"]] = relationship("ExerciseSet", back_populates="strength_exercise", cascade="all, delete-orphan", order_by="ExerciseSet.set_order", lazy="selectin")


class ExerciseSet(Base):
    """An individual active or rest set within a strength exercise."""
    __tablename__ = "exercise_sets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strength_exercise_id: Mapped[int] = mapped_column(Integer, ForeignKey("strength_exercises.id", ondelete="CASCADE"), nullable=False, index=True)
    set_order: Mapped[int] = mapped_column(Integer, default=1)
    set_type: Mapped[str] = mapped_column(String(20), default="ACTIVE")  # ACTIVE, WARMUP
    set_type_source: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)  # AUTO (detected), USER (manual toggle), GARMIN
    reps: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    weight_kg: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    duration_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    rest_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    strength_exercise: Mapped["StrengthExercise"] = relationship("StrengthExercise", back_populates="sets")


class SyncLog(Base):
    """Logs of sync operations with Garmin."""
    __tablename__ = "sync_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sync_start: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    sync_end: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    activities_fetched: Mapped[int] = mapped_column(Integer, default=0)
    activities_new: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="RUNNING")  # SUCCESS, FAILED, RUNNING
    message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)



class ManualSession(Base):
    """Sessions logged by hand (physio / strengthening therapy / mobility) that don't come from Garmin."""
    __tablename__ = "manual_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_date: Mapped[date] = mapped_column(Date, index=True, nullable=False)
    start_time: Mapped[Optional[str]] = mapped_column(String(5), nullable=True)  # "HH:MM"
    category: Mapped[str] = mapped_column(String(30), default="therapy", nullable=False)
    title: Mapped[str] = mapped_column(String(150), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    duration_minutes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    photo_data: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # legacy inline photo (moved to manual_photos)
    photo_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("manual_photos.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    photo: Mapped[Optional["ManualPhoto"]] = relationship("ManualPhoto", lazy="select")


class ManualPhoto(Base):
    """A photo stored once (unique by hash) and shared by every session that uses it."""
    __tablename__ = "manual_photos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sha256: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    data: Mapped[str] = mapped_column(Text, nullable=False)  # compressed image as data URL
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AppMeta(Base):
    """Tiny key/value store (schema + data migration versions)."""
    __tablename__ = "app_meta"

    key: Mapped[str] = mapped_column(String(50), primary_key=True)
    value: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class PlannedRun(Base):
    """Running days the user plans ahead (week/month), used to adjust gym loads."""
    __tablename__ = "planned_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_date: Mapped[date] = mapped_column(Date, unique=True, index=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(20), default="easy", nullable=False)  # easy, intervals, tempo, long, race
    note: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    # structured session pasted by the user (running/workout_text.py) and its Garmin copy
    title: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    workout_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    garmin_workout_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    garmin_schedule_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    send_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class GarminWorkoutPush(Base):
    """Log (and backup) of every gym workout updated/scheduled in Garmin Connect."""
    __tablename__ = "garmin_workout_pushes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    target_date: Mapped[date] = mapped_column(Date, index=True, nullable=False)
    split: Mapped[str] = mapped_column(String(30), nullable=False)
    garmin_workout_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    workout_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    scheduled_workout_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="SUCCESS")  # SUCCESS, FAILED, DRY_RUN, SKIPPED
    message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    changes_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # what was changed per exercise
    backup_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # workout as it was before the update


class ExerciseMedia(Base):
    """
    Demo image for an exercise, downloaded ONCE and served by our API:
    an ExerciseDB GIF, or a free-exercise-db photo pair stored as an animated SVG.
    """
    __tablename__ = "exercise_media"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    exercise_id: Mapped[int] = mapped_column(Integer, ForeignKey("exercises.id", ondelete="CASCADE"), unique=True, index=True, nullable=False)
    source: Mapped[str] = mapped_column(String(30), default="exercisedb", nullable=False)  # exercisedb | freedb
    status: Mapped[str] = mapped_column(String(20), default="PENDING", nullable=False)  # OK, NOT_FOUND, ERROR
    external_id: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    external_name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    source_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    content_type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    data: Mapped[Optional[bytes]] = mapped_column(LargeBinary, nullable=True)
    target_muscles: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # JSON list
    secondary_muscles: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # JSON list
    equipments: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # JSON list
    instructions: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # JSON list
    match_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    locked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)  # chosen by the user: never auto-replaced
    message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class MediaCatalog(Base):
    """
    Local copy of the external exercise catalogs (ExerciseDB ~1500, free-exercise-db ~870).
    Matching new exercises runs against this table, so it costs no API calls.
    """
    __tablename__ = "media_catalog"
    __table_args__ = (UniqueConstraint("source", "external_id", name="uq_media_catalog_source_ext"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(30), nullable=False, index=True)  # exercisedb | freedb
    external_id: Mapped[str] = mapped_column(String(100), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    equipment: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    target: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    media_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)  # GIF, or first photo for freedb
    details_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # muscles, equipment, steps


class GarminExerciseMatch(Base):
    """
    Precomputed link between a Garmin exercise (category|exercise key) and its demo in the media catalog.
    A row with source NULL means "looked, nothing good": it is not searched again.
    """
    __tablename__ = "garmin_exercise_matches"

    garmin_key: Mapped[str] = mapped_column(String(150), primary_key=True)
    source: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    external_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    media_name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    how: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)  # pinned | auto | none
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class DailyWellness(Base):
    """Garmin's daily recovery picture (fetched on each sync): used to adjust gym loads."""
    __tablename__ = "daily_wellness"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    day: Mapped[date] = mapped_column(Date, unique=True, index=True, nullable=False)
    readiness_score: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)       # Training Readiness 0-100
    readiness_level: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)    # POOR, LOW, MODERATE, HIGH, PRIME
    readiness_feedback: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    recovery_minutes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)      # recovery time left at the reading
    readiness_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    sleep_score: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    sleep_seconds: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    hrv_last_night: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    hrv_weekly_avg: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    hrv_status: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)         # BALANCED, UNBALANCED, LOW, POOR
    resting_hr: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    resting_hr_7d: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)        # Garmin's 7-day average
    body_battery_wake: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)    # Body Battery when waking up
    body_battery_high: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    stress_avg: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)           # all-day average stress 0-100
    acwr_percent: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)         # Readiness "training load" factor
    acwr_feedback: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)     # VERY_GOOD ... VERY_POOR
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Injury(Base):
    """A pain / injury the user marked on the body map, with its phased return plan."""
    __tablename__ = "injuries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    zone: Mapped[str] = mapped_column(String(40), nullable=False)          # injuries/zones.py key
    side: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)  # left | right | None (midline)
    pain_type: Mapped[str] = mapped_column(String(20), nullable=False)      # soreness, swelling, sharp ...
    severity: Mapped[str] = mapped_column(String(10), nullable=False)       # mild | moderate | strong
    phase: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 0 rest ... 3 almost normal
    status: Mapped[str] = mapped_column(String(12), default="active", nullable=False)  # active | resolved
    started_on: Mapped[date] = mapped_column(Date, nullable=False)
    next_checkin: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    same_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    see_professional: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    note: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    resolved_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    checkins: Mapped[List["InjuryCheckin"]] = relationship(
        back_populates="injury", cascade="all, delete-orphan", order_by="InjuryCheckin.id"
    )


class InjuryCheckin(Base):
    """'How is it going?' answers: each one moves the plan forward, holds it or steps it back."""
    __tablename__ = "injury_checkins"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    injury_id: Mapped[int] = mapped_column(ForeignKey("injuries.id", ondelete="CASCADE"), index=True)
    day: Mapped[date] = mapped_column(Date, nullable=False)
    answer: Mapped[str] = mapped_column(String(12), nullable=False)  # better | same | worse | healed
    phase_before: Mapped[int] = mapped_column(Integer, nullable=False)
    phase_after: Mapped[int] = mapped_column(Integer, nullable=False)
    note: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    injury: Mapped["Injury"] = relationship(back_populates="checkins")
