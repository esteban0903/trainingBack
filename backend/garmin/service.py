"""
Garmin Integration Service
==========================
Isolated backend service encapsulating Garmin Connect API interaction,
session tokens management, duplicate prevention, and sync orchestration.
Can be easily swapped for Garmin's official Health API in the future.
"""

import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy.orm import Session

from ..running.effort import add_breaks, has_breaks

from .inspect_account import get_tokenstore_path, init_garmin_client
from .mock_provider import generate_mock_dataset
from ..activities.parser import (
    fill_effort_metrics,
    parse_activity_summary,
    parse_running_activity,
    parse_strength_workout,
)
from ..database.models import Activity, Exercise, SyncLog
from ..workouts.naming import resolve_activity_naming
from .token_store import keep_saved, restore_from_db, save_to_db

logger = logging.getLogger("garmin_service")


class GarminSyncException(Exception):
    pass


class GarminService:
    def __init__(self):
        self.mock_mode = os.getenv("MOCK_GARMIN", "false").lower() in ("true", "1", "yes")
        self.client = None
        self._mock_data = None

    def _get_client(self):
        if self.mock_mode:
            return None

        token_path = get_tokenstore_path()
        # another instance (or the local app) may have renewed the session meanwhile
        if restore_from_db(token_path):
            self.client = None

        if self.client is None:
            email = os.getenv("GARMIN_EMAIL")
            password = os.getenv("GARMIN_PASSWORD")

            # Never fall back to fake data silently: that would write mock
            # activities into the real database. Mock mode is opt-in only
            # (MOCK_GARMIN=true).
            if not token_path.exists() and (not email or not password):
                raise GarminSyncException(
                    "No Garmin credentials or session tokens found. Set GARMIN_EMAIL/GARMIN_PASSWORD "
                    "(or MOCK_GARMIN=true for local testing)."
                )

            try:
                self.client = init_garmin_client(email, password, token_path)
                keep_saved(self.client, token_path)
                save_to_db(token_path)
            except Exception as e:
                logger.error(f"Fallo al autenticar con Garmin Connect: {e}")
                raise GarminSyncException(f"Garmin Connect authentication failed: {e}")

        return self.client

    def sync_activities(
        self,
        db: Session,
        start_date_str: Optional[str] = None,
        limit: int = 100
    ) -> Dict[str, Any]:
        """
        Synchronizes historical or incremental activities from Garmin Connect,
        preventing duplicate entries.
        """
        if not start_date_str:
            start_date_str = os.getenv("DEFAULT_START_DATE", "2025-07-07")

        start_date = datetime.strptime(start_date_str[:10], "%Y-%m-%d")
        sync_log = SyncLog(sync_start=datetime.utcnow(), status="RUNNING")
        db.add(sync_log)
        db.commit()

        try:
            client = self._get_client()

            if self.mock_mode:
                logger.info("Sincronizando desde el Mock Provider de Garmin...")
                if not self._mock_data:
                    self._mock_data = generate_mock_dataset()
                raw_activities = self._mock_data["activities"]
                exercise_sets_dict = self._mock_data["exercise_sets"]
                splits_dict = self._mock_data["splits"]
            else:
                logger.info(f"Sincronizando desde Garmin Connect oficial/no-oficial (límite={limit})...")
                raw_activities = client.get_activities(0, limit)
                exercise_sets_dict = {}
                splits_dict = {}

            fetched_count = len(raw_activities)
            new_activities_count = 0

            for raw_act in raw_activities:
                garmin_id = int(raw_act.get("activityId"))

                # 1. Check if activity already exists in database
                existing = db.query(Activity).filter(Activity.garmin_activity_id == garmin_id).first()
                if existing:
                    # Already stored: only fill Garmin's effort metrics if they were missing
                    fill_effort_metrics(existing, raw_act)
                    if (not self.mock_mode and existing.activity_type == "RUNNING" and not has_breaks(existing)
                            and existing.start_time_local >= datetime.utcnow() - timedelta(days=14)):
                        add_breaks(existing, client)
                    continue

                # 2. Parse summary
                summary_data = parse_activity_summary(raw_act)

                # Skip if activity is before start_date
                if summary_data["start_time_local"] < start_date:
                    continue

                act_entity = Activity(**summary_data)
                db.add(act_entity)
                db.flush()  # assign act_entity.id

                # 3. Handle Running
                if act_entity.activity_type == "RUNNING":
                    raw_splits = None
                    if self.mock_mode:
                        raw_splits = splits_dict.get(garmin_id)
                    else:
                        try:
                            raw_splits = client.get_activity_splits(str(garmin_id))
                        except Exception as e:
                            logger.warning(f"No se pudieron obtener splits para carrera {garmin_id}: {e}")

                    running_obj = parse_running_activity(act_entity, raw_act, raw_splits)
                    db.add(running_obj)
                    if not self.mock_mode:
                        add_breaks(act_entity, client)

                # 4. Handle Strength Training
                elif act_entity.activity_type == "STRENGTH_TRAINING":
                    raw_sets = None
                    if self.mock_mode:
                        raw_sets = exercise_sets_dict.get(garmin_id, {})
                    else:
                        try:
                            raw_sets = client.get_activity_exercise_sets(garmin_id)
                        except Exception as e:
                            logger.warning(f"No se pudieron obtener exerciseSets para fuerza {garmin_id}: {e}")
                            raw_sets = {}

                    strength_obj = parse_strength_workout(db, act_entity, raw_sets)
                    db.add(strength_obj)

                    # Name didn't say which split it was (e.g. Garmin's default "Strength"):
                    # infer it from the exercises that were logged.
                    if act_entity.workout_split is None and strength_obj.exercises:
                        pairs = []
                        for se in strength_obj.exercises:
                            ex = db.get(Exercise, se.exercise_id)
                            if ex:
                                grp = ex.metadata_info.muscle_group if ex.metadata_info else "Other"
                                pairs.append((ex.display_name, grp))
                        name, split = resolve_activity_naming(
                            act_entity.original_name, "STRENGTH_TRAINING", act_entity.raw_type_key or "", pairs
                        )
                        act_entity.activity_name = name
                        act_entity.workout_split = split

                new_activities_count += 1

            db.commit()

            sync_log.sync_end = datetime.utcnow()
            sync_log.activities_fetched = fetched_count
            sync_log.activities_new = new_activities_count
            sync_log.status = "SUCCESS"
            sync_log.message = f"Sincronización completada. {new_activities_count} nuevas actividades importadas."
            db.commit()

            return {
                "status": "SUCCESS",
                "activities_fetched": fetched_count,
                "activities_new": new_activities_count,
                "mock_mode": self.mock_mode,
            }

        except Exception as e:
            db.rollback()
            sync_log.sync_end = datetime.utcnow()
            sync_log.status = "FAILED"
            sync_log.message = str(e)
            db.commit()
            logger.error(f"Error durante sincronización: {e}", exc_info=True)
            raise GarminSyncException(f"Error de sincronización: {e}")

    def get_status(self, db: Session) -> Dict[str, Any]:
        """Returns the current connection and sync status."""
        try:
            last_log = db.query(SyncLog).order_by(SyncLog.id.desc()).first()
            token_path = get_tokenstore_path()
            total_activities = db.query(Activity).count()

            return {
                "has_tokens": token_path.exists(),
                "mock_mode": self.mock_mode,
                "total_activities_stored": total_activities,
                "last_sync": {
                    "start": last_log.sync_start.isoformat() if last_log and last_log.sync_start else None,
                    "status": last_log.status if last_log else "NO_SYNC_YET",
                    "new_activities": last_log.activities_new if last_log else 0,
                    "message": last_log.message if last_log else None,
                } if last_log else None
            }
        except Exception as e:
            logger.error(f"Error getting system status: {e}", exc_info=True)
            return {
                "has_tokens": False,
                "mock_mode": self.mock_mode,
                "total_activities_stored": 0,
                "last_sync": None,
                "error": str(e),
            }


garmin_service = GarminService()

