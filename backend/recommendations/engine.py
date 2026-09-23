"""
Transparent Next Week Recommendations Engine
============================================
Generates rule-based exercise suggestions (weight, sets, reps) grounded
strictly in user training history, without medical claims or black-box predictions.
Includes transparent reasons[] and data-completeness confidence.
"""

from typing import Any, Dict, List, Optional
from sqlalchemy.orm import Session

from ..database.models import Activity, Exercise, ExerciseMetadata, StrengthExercise, StrengthWorkout


def generate_exercise_recommendation(db: Session, exercise: Exercise) -> Optional[Dict[str, Any]]:
    """
    Analyzes the last 1-4 sessions of a specific exercise and outputs transparent
    suggestions for weight, sets, reps, and human-readable reasons.
    """
    # Fetch recent instances of this exercise ordered descending by date
    recent_instances = (
        db.query(StrengthExercise, Activity.start_time_local)
        .join(StrengthWorkout, StrengthExercise.workout_id == StrengthWorkout.id)
        .join(Activity, StrengthWorkout.activity_id == Activity.id)
        .filter(StrengthExercise.exercise_id == exercise.id)
        .order_by(Activity.start_time_local.desc())
        .limit(4)
        .all()
    )

    if not recent_instances:
        return None

    sessions = [inst[0] for inst in recent_instances]
    latest = sessions[0]

    latest_weight = latest.best_weight_kg
    latest_reps = latest.max_reps
    latest_sets = latest.total_active_sets
    latest_vol = latest.total_volume_kg

    reasons: List[str] = []
    confidence = 0.5  # base confidence for 1 session

    # Target rep ranges standard
    if latest_reps >= 10:
        base_rep_range = "8-10"
        high_rep_threshold = 10
    elif latest_reps >= 8:
        base_rep_range = "6-8"
        high_rep_threshold = 8
    else:
        base_rep_range = "5-6"
        high_rep_threshold = 6

    suggested_weight = latest_weight
    suggested_sets = latest_sets
    suggested_reps = base_rep_range

    # Multi-session comparison
    if len(sessions) >= 2:
        prev = sessions[1]
        confidence = 0.8

        # 1. Progression check: has user completed top reps in 2 consecutive sessions?
        if latest_weight == prev.best_weight_kg and latest_reps >= high_rep_threshold and prev.max_reps >= high_rep_threshold:
            # Suggest progressive overload in weight (5 lb or 2.5 lb plates)
            increment = 5.0 if latest_weight >= 80.0 else 2.5
            suggested_weight = round(latest_weight + increment, 1)
            suggested_reps = "6-8" if high_rep_threshold >= 8 else "4-6"
            suggested_sets = latest_sets
            reasons.append(f"Completaste {latest_weight} lb con {latest_reps} reps durante tus 2 últimas sesiones.")
            reasons.append(f"Alcanzaste el rango superior de repeticiones ({high_rep_threshold}+ reps), por lo que se sugiere un aumento moderado de +{increment} lb.")
        elif latest_weight > prev.best_weight_kg:
            # User recently bumped weight: consolidate current weight
            suggested_weight = latest_weight
            suggested_sets = latest_sets
            target_top_reps = latest_reps + 1
            suggested_reps = f"{latest_reps}-{target_top_reps}"
            reasons.append(f"Subiste a {latest_weight} lb en tu última sesión con {latest_reps} reps.")
            reasons.append("Se recomienda consolidar este peso buscando 1-2 repeticiones adicionales antes de volver a incrementar carga.")
        elif latest_reps > prev.max_reps and latest_weight == prev.best_weight_kg:
            # Reps progression achieved
            suggested_weight = latest_weight
            suggested_sets = latest_sets
            suggested_reps = f"{latest_reps}-{latest_reps + 1}"
            reasons.append(f"Progresaste en repeticiones: de {prev.max_reps} a {latest_reps} reps con {latest_weight} lb.")
            reasons.append("Mantén el peso actual y busca consolidar el rango superior.")
        elif latest_reps < prev.max_reps and latest_weight == prev.best_weight_kg:
            # Performance dipped slightly
            suggested_weight = latest_weight
            suggested_sets = latest_sets
            suggested_reps = f"{latest_reps}-{prev.max_reps}"
            reasons.append(f"Tus repeticiones bajaron de {prev.max_reps} a {latest_reps} reps con {latest_weight} lb.")
            reasons.append("Se aconseja mantener el mismo peso y enfocar la recuperación para retomar las repeticiones previas.")
        else:
            suggested_weight = latest_weight
            suggested_sets = latest_sets
            suggested_reps = base_rep_range
            reasons.append(f"Rendimiento estable en {latest_weight} lb con {latest_reps} reps.")
    else:
        # Only 1 session recorded
        reasons.append(f"Registrada 1 sesión con {latest_weight} lb × {latest_reps} reps.")
        reasons.append("Se recomienda mantener el peso y buscar consistencia en repeticiones.")

    # Sets logic: evaluate volume tolerance over 3+ sessions
    if len(sessions) >= 3:
        confidence = 0.95
        stable_consistency = all(s.total_active_sets == latest_sets for s in sessions[:3])
        if stable_consistency and latest_sets < 4 and latest_reps >= high_rep_threshold:
            reasons.append(f"Llevas 3 sesiones consistentes con {latest_sets} series y buen volumen; puedes probar una serie adicional si la recuperación lo permite.")
        else:
            reasons.append(f"Mantener {suggested_sets} series de trabajo para asegurar volumen y recuperación óptima.")
    else:
        reasons.append(f"Mantener {suggested_sets} series.")

    muscle_group = exercise.metadata_info.muscle_group if exercise.metadata_info else "Otros"

    return {
        "exercise_id": exercise.id,
        "exercise_name": exercise.display_name,
        "raw_name": exercise.name,
        "muscle_group": muscle_group,
        "latest_performance": {
            "weight_lb": latest_weight,
            "weight_kg": latest_weight,
            "reps": latest_reps,
            "sets": latest_sets,
            "volume_lb": latest_vol,
            "volume_kg": latest_vol,
        },
        "suggested_weight": suggested_weight,
        "suggested_sets": suggested_sets,
        "suggested_reps": suggested_reps,
        "confidence": confidence,
        "reasons": reasons,
    }


def get_all_recommendations(db: Session) -> List[Dict[str, Any]]:
    """Generates recommendations for all active exercises."""
    exercises = db.query(Exercise).all()
    recommendations = []
    for ex in exercises:
        rec = generate_exercise_recommendation(db, ex)
        if rec:
            recommendations.append(rec)

    # Sort by confidence descending and display name
    recommendations.sort(key=lambda r: (r["confidence"], r["exercise_name"]), reverse=True)
    return recommendations

