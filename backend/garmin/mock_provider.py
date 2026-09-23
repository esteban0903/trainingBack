"""
High-Fidelity Mock Provider for Garmin Connect
==============================================
Generates and serves authentic Garmin JSON data structures matching the
official Garmin Connect internal API for Running and Strength Training.
Enables full development, analytics validation, and testing from 2026-03-23 onwards.
"""

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List


def generate_mock_dataset() -> Dict[str, Any]:
    """
    Generates realistic historical workout data from 2026-03-23 to 2026-09-22:
    - Running activities with kilometer splits and heart rate.
    - Strength training workouts with exercises, sets (weight in grams), reps, volume.
    - Demonstrates skipped weeks and progression (e.g., Bench Press).
    - Days with multiple activities (Running + Gym).
    """
    base_date = datetime(2026, 3, 23, 8, 0, 0)  # Lunes 23 de Marzo de 2026
    current_date = datetime(2026, 9, 22, 14, 0, 0)

    activities: List[Dict[str, Any]] = []
    exercise_sets_by_activity: Dict[int, Dict[str, Any]] = {}
    splits_by_activity: Dict[int, Dict[str, Any]] = {}
    activity_details_by_activity: Dict[int, Dict[str, Any]] = {}

    activity_id_counter = 1000100

    # Week counter from 0 onwards
    weeks_count = int((current_date - base_date).days / 7) + 1

    # Progression profile for Bench Press:
    # Week 0 (23 Mar): 60kg x 8 (3 sets)
    # Week 1 (30 Mar): SKIPPED (user requirement: test skipped week)
    # Week 2 (06 Apr): 62.5kg x 8 (3 sets) -> tests last_valid_session comparison vs Week 0!
    # Week 3 (13 Apr): 62.5kg x 10 (3 sets) -> reps progression with same weight
    # Week 4 (20 Apr): 65kg x 8 (3 sets) -> weight progression
    # ... up to September
    bench_progress = [
        {"weight_kg": 60.0, "reps": 8, "sets": 3},   # Week 0: 23 Mar
        None,                                        # Week 1: 30 Mar (Skipped)
        {"weight_kg": 62.5, "reps": 8, "sets": 3},   # Week 2: 06 Apr
        {"weight_kg": 62.5, "reps": 10, "sets": 3},  # Week 3: 13 Apr
        {"weight_kg": 65.0, "reps": 8, "sets": 3},   # Week 4: 20 Apr
        {"weight_kg": 65.0, "reps": 9, "sets": 3},   # Week 5: 27 Apr
        {"weight_kg": 67.5, "reps": 8, "sets": 3},   # Week 6: 04 May
        {"weight_kg": 67.5, "reps": 8, "sets": 3},   # Week 7: 11 May
        {"weight_kg": 70.0, "reps": 7, "sets": 3},   # Week 8: 18 May
        None,                                        # Week 9: 25 May (Deload/Skipped)
        {"weight_kg": 70.0, "reps": 8, "sets": 3},   # Week 10: 01 Jun
        {"weight_kg": 72.5, "reps": 8, "sets": 3},   # Week 11: 08 Jun
        {"weight_kg": 72.5, "reps": 9, "sets": 3},   # Week 12: 15 Jun
        {"weight_kg": 75.0, "reps": 7, "sets": 3},   # Week 13: 22 Jun
        {"weight_kg": 75.0, "reps": 8, "sets": 3},   # Week 14: 29 Jun
        {"weight_kg": 75.0, "reps": 8, "sets": 4},   # Week 15: 06 Jul
        {"weight_kg": 77.5, "reps": 6, "sets": 4},   # Week 16: 13 Jul
        {"weight_kg": 77.5, "reps": 8, "sets": 4},   # Week 17: 20 Jul
        {"weight_kg": 80.0, "reps": 6, "sets": 3},   # Week 18: 27 Jul
        {"weight_kg": 80.0, "reps": 7, "sets": 3},   # Week 19: 03 Aug
        {"weight_kg": 80.0, "reps": 8, "sets": 3},   # Week 20: 10 Aug
        {"weight_kg": 82.5, "reps": 6, "sets": 3},   # Week 21: 17 Aug
        {"weight_kg": 82.5, "reps": 8, "sets": 3},   # Week 22: 24 Aug
        {"weight_kg": 85.0, "reps": 6, "sets": 3},   # Week 23: 31 Aug
        {"weight_kg": 85.0, "reps": 7, "sets": 3},   # Week 24: 07 Sep
        {"weight_kg": 85.0, "reps": 8, "sets": 3},   # Week 25: 14 Sep
        {"weight_kg": 87.5, "reps": 6, "sets": 3},   # Week 26: 21 Sep (Current week)
    ]

    for w in range(min(weeks_count, len(bench_progress))):
        week_monday = base_date + timedelta(weeks=w)
        if week_monday > current_date:
            break

        # --- LUNES: Push Gym + Morning Run (Multiple workouts in 1 day test) ---
        # 1. Morning Run (Lunes 07:15)
        run_dt = week_monday.replace(hour=7, minute=15)
        if run_dt <= current_date:
            act_id = activity_id_counter
            activity_id_counter += 1
            distance_m = 6000.0 + (w % 5) * 500.0  # 6km - 8km
            duration_s = distance_m / 3.33  # ~5:00 min/km pace (~30-40 min)
            avg_speed = distance_m / duration_s
            avg_hr = 152 + (w % 6)
            max_hr = avg_hr + 18
            calories = int(distance_m * 0.065)

            run_act = {
                "activityId": act_id,
                "activityName": "Morning Easy Run",
                "activityType": {
                    "typeId": 1,
                    "typeKey": "running",
                    "parentTypeId": 17,
                },
                "startTimeLocal": run_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "startTimeGMT": run_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "duration": round(duration_s, 1),
                "elapsedDuration": round(duration_s + 45.0, 1),
                "movingDuration": round(duration_s, 1),
                "distance": round(distance_m, 1),
                "averageSpeed": round(avg_speed, 3),
                "maxSpeed": round(avg_speed * 1.25, 3),
                "calories": calories,
                "averageHR": avg_hr,
                "maxHR": max_hr,
                "elevationGain": 35.0 + (w % 4) * 10,
                "elevationLoss": 35.0 + (w % 4) * 10,
                "avgCadence": 170 + (w % 5),
                "avgStrideLength": 105.0,
            }
            activities.append(run_act)
            activity_details_by_activity[act_id] = run_act

            # Splits for each km
            num_kms = int(distance_m / 1000)
            laps = []
            for k in range(1, num_kms + 1):
                km_time = 300.0 + (k % 3) * 6 - (w % 2) * 4  # ~5:00 - 5:10 min/km
                km_speed = 1000.0 / km_time
                laps.append({
                    "lapIndex": k,
                    "startTimeGMT": (run_dt + timedelta(seconds=sum(300 for _ in range(k-1)))).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "distance": 1000.0,
                    "duration": km_time,
                    "movingDuration": km_time,
                    "averageSpeed": round(km_speed, 3),
                    "maxSpeed": round(km_speed * 1.15, 3),
                    "averageHR": avg_hr - 5 + k * 3,
                    "maxHR": avg_hr + k * 3 + 5,
                    "calories": int(calories / num_kms),
                    "elevationGain": 5.0,
                    "elevationLoss": 5.0,
                })
            splits_by_activity[act_id] = {
                "activityId": act_id,
                "lapDTOs": laps,
            }

        # 2. Evening Strength Training (Lunes 18:30: Push)
        gym_dt = week_monday.replace(hour=18, minute=30)
        bench_data = bench_progress[w]
        if gym_dt <= current_date and bench_data is not None:
            act_id = activity_id_counter
            activity_id_counter += 1
            duration_s = 3600.0  # 60 min

            gym_act = {
                "activityId": act_id,
                "activityName": "Strength: Push (Pecho / Hombro / Tríceps)",
                "activityType": {
                    "typeId": 13,
                    "typeKey": "strength_training",
                    "parentTypeId": 29,
                },
                "startTimeLocal": gym_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "startTimeGMT": gym_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "duration": duration_s,
                "elapsedDuration": duration_s + 120.0,
                "movingDuration": 1500.0,
                "distance": 0.0,
                "averageSpeed": 0.0,
                "calories": 420,
                "averageHR": 128,
                "maxHR": 164,
            }
            activities.append(gym_act)
            activity_details_by_activity[act_id] = gym_act

            # Build exerciseSets (Garmin returns weights in grams)
            raw_sets = []
            order = 1

            # Exercise 1: Bench Press (Progressive)
            b_weight_g = bench_data["weight_kg"] * 1000.0
            b_reps = bench_data["reps"]
            for s in range(bench_data["sets"]):
                # Active set
                raw_sets.append({
                    "setOrder": order,
                    "setType": "ACTIVE",
                    "exerciseCategory": "BENCH_PRESS",
                    "exerciseName": "BARBELL_BENCH_PRESS",
                    "reps": b_reps,
                    "weight": b_weight_g,
                    "duration": 35.0,
                    "startTime": (gym_dt + timedelta(minutes=s * 3)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                })
                order += 1
                # Rest set
                raw_sets.append({
                    "setOrder": order,
                    "setType": "REST",
                    "exerciseCategory": None,
                    "exerciseName": None,
                    "reps": None,
                    "weight": None,
                    "duration": 120.0,
                    "startTime": (gym_dt + timedelta(minutes=s * 3, seconds=35)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                })
                order += 1

            # Exercise 2: Incline Dumbbell Press (Pecho)
            inc_weight_g = (22.0 + (w // 6) * 2.0) * 1000.0
            for s in range(3):
                raw_sets.append({
                    "setOrder": order,
                    "setType": "ACTIVE",
                    "exerciseCategory": "BENCH_PRESS",
                    "exerciseName": "INCLINE_DUMBBELL_BENCH_PRESS",
                    "reps": 10,
                    "weight": inc_weight_g,
                    "duration": 30.0,
                    "startTime": (gym_dt + timedelta(minutes=15 + s * 2)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                })
                order += 1
                raw_sets.append({
                    "setOrder": order,
                    "setType": "REST",
                    "duration": 90.0,
                })
                order += 1

            # Exercise 3: Shoulder Overhead Press (Hombro)
            ohp_weight_g = (40.0 + (w // 4) * 2.5) * 1000.0
            for s in range(3):
                raw_sets.append({
                    "setOrder": order,
                    "setType": "ACTIVE",
                    "exerciseCategory": "SHOULDER_PRESS",
                    "exerciseName": "OVERHEAD_BARBELL_PRESS",
                    "reps": 8,
                    "weight": ohp_weight_g,
                    "duration": 30.0,
                    "startTime": (gym_dt + timedelta(minutes=25 + s * 2)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                })
                order += 1
                raw_sets.append({"setOrder": order, "setType": "REST", "duration": 90.0})
                order += 1

            # Exercise 4: Triceps Pushdown (Tríceps)
            tri_weight_g = (25.0 + (w // 5) * 2.5) * 1000.0
            for s in range(3):
                raw_sets.append({
                    "setOrder": order,
                    "setType": "ACTIVE",
                    "exerciseCategory": "TRICEPS_EXTENSION",
                    "exerciseName": "CABLE_TRICEPS_PUSHDOWN",
                    "reps": 12,
                    "weight": tri_weight_g,
                    "duration": 28.0,
                    "startTime": (gym_dt + timedelta(minutes=35 + s * 2)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                })
                order += 1
                raw_sets.append({"setOrder": order, "setType": "REST", "duration": 60.0})
                order += 1

            exercise_sets_by_activity[act_id] = {
                "activityId": act_id,
                "exerciseSets": raw_sets,
            }

        # --- MIÉRCOLES: Strength Pull (Espalda / Bíceps) ---
        pull_dt = (week_monday + timedelta(days=2)).replace(hour=18, minute=30)
        if pull_dt <= current_date:
            act_id = activity_id_counter
            activity_id_counter += 1
            duration_s = 3400.0

            gym_act = {
                "activityId": act_id,
                "activityName": "Strength: Pull (Espalda / Bíceps)",
                "activityType": {
                    "typeId": 13,
                    "typeKey": "strength_training",
                    "parentTypeId": 29,
                },
                "startTimeLocal": pull_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "startTimeGMT": pull_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "duration": duration_s,
                "calories": 405,
                "averageHR": 125,
                "maxHR": 160,
            }
            activities.append(gym_act)
            activity_details_by_activity[act_id] = gym_act

            raw_sets = []
            order = 1
            # Barbell Row (Espalda)
            row_weight_g = (55.0 + (w // 5) * 2.5) * 1000.0
            for s in range(3):
                raw_sets.append({
                    "setOrder": order,
                    "setType": "ACTIVE",
                    "exerciseCategory": "ROW",
                    "exerciseName": "BARBELL_BENT_OVER_ROW",
                    "reps": 8,
                    "weight": row_weight_g,
                    "duration": 32.0,
                    "startTime": (pull_dt + timedelta(minutes=s * 3)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                })
                order += 1
                raw_sets.append({"setOrder": order, "setType": "REST", "duration": 120.0})
                order += 1

            # Lat Pulldown (Espalda)
            lat_weight_g = (60.0 + (w // 6) * 5.0) * 1000.0
            for s in range(3):
                raw_sets.append({
                    "setOrder": order,
                    "setType": "ACTIVE",
                    "exerciseCategory": "PULL_UP",
                    "exerciseName": "LAT_PULLDOWN",
                    "reps": 10,
                    "weight": lat_weight_g,
                    "duration": 30.0,
                })
                order += 1
                raw_sets.append({"setOrder": order, "setType": "REST", "duration": 90.0})
                order += 1

            # Biceps Curl (Bíceps)
            curl_weight_g = (14.0 + (w // 8) * 2.0) * 1000.0
            for s in range(3):
                raw_sets.append({
                    "setOrder": order,
                    "setType": "ACTIVE",
                    "exerciseCategory": "CURL",
                    "exerciseName": "DUMBBELL_BICEPS_CURL",
                    "reps": 10,
                    "weight": curl_weight_g,
                    "duration": 25.0,
                })
                order += 1
                raw_sets.append({"setOrder": order, "setType": "REST", "duration": 60.0})
                order += 1

            exercise_sets_by_activity[act_id] = {
                "activityId": act_id,
                "exerciseSets": raw_sets,
            }

        # --- VIERNES: Strength Leg (Pierna / Abdomen) ---
        leg_dt = (week_monday + timedelta(days=4)).replace(hour=18, minute=0)
        if leg_dt <= current_date:
            act_id = activity_id_counter
            activity_id_counter += 1
            duration_s = 3900.0

            gym_act = {
                "activityId": act_id,
                "activityName": "Strength: Legs (Sentadilla / Pierna)",
                "activityType": {
                    "typeId": 13,
                    "typeKey": "strength_training",
                    "parentTypeId": 29,
                },
                "startTimeLocal": leg_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "startTimeGMT": leg_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "duration": duration_s,
                "calories": 480,
                "averageHR": 135,
                "maxHR": 172,
            }
            activities.append(gym_act)
            activity_details_by_activity[act_id] = gym_act

            raw_sets = []
            order = 1
            # Squat (Pierna)
            squat_weight_g = (80.0 + (w // 4) * 5.0) * 1000.0
            for s in range(4):
                raw_sets.append({
                    "setOrder": order,
                    "setType": "ACTIVE",
                    "exerciseCategory": "SQUAT",
                    "exerciseName": "BARBELL_BACK_SQUAT",
                    "reps": 8,
                    "weight": squat_weight_g,
                    "duration": 40.0,
                })
                order += 1
                raw_sets.append({"setOrder": order, "setType": "REST", "duration": 150.0})
                order += 1

            exercise_sets_by_activity[act_id] = {
                "activityId": act_id,
                "exerciseSets": raw_sets,
            }

        # --- DOMINGO: Long Running ---
        sun_dt = (week_monday + timedelta(days=6)).replace(hour=8, minute=30)
        if sun_dt <= current_date:
            act_id = activity_id_counter
            activity_id_counter += 1
            distance_m = 10000.0 + (w % 4) * 1000.0  # 10km - 13km
            duration_s = distance_m / 3.25  # ~5:07 min/km
            avg_speed = distance_m / duration_s
            avg_hr = 158
            max_hr = 175
            calories = int(distance_m * 0.068)

            run_act = {
                "activityId": act_id,
                "activityName": "Sunday Long Run",
                "activityType": {
                    "typeId": 1,
                    "typeKey": "running",
                    "parentTypeId": 17,
                },
                "startTimeLocal": sun_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "startTimeGMT": sun_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "duration": round(duration_s, 1),
                "distance": round(distance_m, 1),
                "averageSpeed": round(avg_speed, 3),
                "maxSpeed": round(avg_speed * 1.2, 3),
                "calories": calories,
                "averageHR": avg_hr,
                "maxHR": max_hr,
                "elevationGain": 85.0,
                "elevationLoss": 85.0,
                "avgCadence": 172,
            }
            activities.append(run_act)
            activity_details_by_activity[act_id] = run_act

            num_kms = int(distance_m / 1000)
            laps = []
            for k in range(1, num_kms + 1):
                km_time = 308.0 - (k % 4) * 3
                km_speed = 1000.0 / km_time
                laps.append({
                    "lapIndex": k,
                    "startTimeGMT": (sun_dt + timedelta(seconds=(k-1)*308)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "distance": 1000.0,
                    "duration": km_time,
                    "averageSpeed": round(km_speed, 3),
                    "maxSpeed": round(km_speed * 1.12, 3),
                    "averageHR": avg_hr - 8 + k * 1.5,
                    "maxHR": avg_hr + k * 1.5 + 4,
                    "calories": int(calories / num_kms),
                })
            splits_by_activity[act_id] = {
                "activityId": act_id,
                "lapDTOs": laps,
            }

    # Sort activities descending by start time (most recent first) as Garmin returns
    activities.sort(key=lambda a: a["startTimeLocal"], reverse=True)

    return {
        "activities": activities,
        "exercise_sets": exercise_sets_by_activity,
        "splits": splits_by_activity,
        "details": activity_details_by_activity,
    }


def save_mock_samples_to_disk():
    """Saves representative sample files in backend/samples/ matching Garmin structure."""
    data = generate_mock_dataset()
    samples_dir = Path(__file__).resolve().parent.parent / "samples"
    samples_dir.mkdir(parents=True, exist_ok=True)

    # 1. Activities list
    with open(samples_dir / "sample_activities_summary.json", "w", encoding="utf-8") as f:
        json.dump(data["activities"][:20], f, indent=2, ensure_ascii=False)

    # Find first running and strength
    running_id = next((a["activityId"] for a in data["activities"] if a["activityType"]["typeKey"] == "running"), None)
    strength_id = next((a["activityId"] for a in data["activities"] if a["activityType"]["typeKey"] == "strength_training"), None)

    if running_id:
        with open(samples_dir / "sample_running_activity.json", "w", encoding="utf-8") as f:
            json.dump(data["details"][running_id], f, indent=2, ensure_ascii=False)
        with open(samples_dir / "sample_running_splits.json", "w", encoding="utf-8") as f:
            json.dump(data["splits"][running_id], f, indent=2, ensure_ascii=False)

    if strength_id:
        with open(samples_dir / "sample_strength_activity.json", "w", encoding="utf-8") as f:
            json.dump(data["details"][strength_id], f, indent=2, ensure_ascii=False)
        with open(samples_dir / "sample_strength_exercise_sets.json", "w", encoding="utf-8") as f:
            json.dump(data["exercise_sets"][strength_id], f, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    save_mock_samples_to_disk()
    print("Realistic mock samples successfully written to backend/samples/!")

