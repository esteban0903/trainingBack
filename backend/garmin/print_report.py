import json
import sys

def main():
    sys.stdout.reconfigure(encoding="utf-8")
    with open("backend/samples/first_month_report.json", encoding="utf-8") as f:
        rep = json.load(f)

    for k, week in rep.items():
        print(f"\n=======================================================")
        print(f"📅 {week['label']} - Total actividades: {len(week['activities'])}")
        print(f"=======================================================")

        for act in week["activities"]:
            print(f"\n👉 {act['type']}: {act['name']}")
            print(f"   Fecha: {act['date']} | Duración: {act['duration_min']} min | Calorías: {act['calories']} kcal | FC Media: {act['hr']} bpm")

            if act["type"] == "RUNNING":
                d = act["details"]
                print(f"   🏃 Running: {d.get('distance_km')} km a ritmo de {d.get('pace')}")
                if d.get("splits"):
                    print("   Km Splits:")
                    for s in d["splits"]:
                        print(f"      Km {s['km']}: {s['pace']} | FC: {s['hr']} bpm")

            elif act["type"] == "STRENGTH_TRAINING":
                d = act["details"]
                print(f"   🏋️ Gym: {d.get('total_volume_kg')} kg volumen total | {d.get('total_sets')} series de trabajo | {d.get('exercises_count')} ejercicios")
                if d.get("exercises"):
                    print("   Ejercicios realizados:")
                    for ex in d["exercises"]:
                        print(f"      • {ex['name']} ({ex['muscle_group']}): {ex['weight_kg']} kg × {ex['reps']} reps | {ex['sets']} series | Vol: {ex['volume_kg']} kg | {ex['progression']}")

if __name__ == "__main__":
    main()

