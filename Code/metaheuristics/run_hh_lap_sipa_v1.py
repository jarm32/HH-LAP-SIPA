# Script de ejecución de HH-LAP-SIPA V1 --> carga instancias, ejecuta la heurística y muestra/guarda el Pareto + estadísticas.

# Ejecutar desde Code:
# python -m metaheuristics.run_hh_lap_sipa_v1

# --------------------------------------------------
# Librerías
# --------------------------------------------------

import os

from metaheuristics.scripts.hh_lap_sipa_v1 import run_hh_lap_sipa_v1
from tools.multiobjective_search import print_pareto_set, save_results_to_txt
from tools.evaluator import ObjectiveWeights
from tools.problem import load_instance


# --------------------------------------------------
# Ejecución principal
# --------------------------------------------------

def main():
    """
    Carga las instancias seleccionadas, ejecuta HH-LAP-SIPA V1 y muestra/guarda resultados.
    """
    # Algoritmo empleado
    modelo = "hh_lap_sipa_v1"

    # Crear los directorios de resultados si no existen
    os.makedirs("results/statistics", exist_ok=True)
    os.makedirs("results/assignments", exist_ok=True)

    # Tamaños de instancia e índices que se quieren ejecutar
    for n_students in [200, 400, 600, 800, 1000]:
        for j in range(4):
            instance_path = f"inst_creator/output/problem_instance_ext_{n_students}_{j}.txt"
            instance_name = instance_path.split("/")[-1]
            problem = load_instance(instance_path)

            # Pesos para la evaluación auxiliar
            weights = ObjectiveWeights(alpha=0.35, beta=0.35, gamma=0.20, delta=0.10)

            # Ejecución HH-LAP-SIPA V1
            result = run_hh_lap_sipa_v1(
                problem=problem,
                weights=weights,
                time_limit_seconds=300,
                max_iterations=None,
                max_pareto_size=None,
                base_seed=1234,
                placement_max_attempts=50,
                lap_solver="lapjv",
                normalize_student_dist=True,
                normalize_supervision_dist=True,
                verbose=True,
            )

            # Mostrar estadísticas
            print("\n=== STATS ===")
            for k, v in result["stats"].items():
                print(k, v)

            # Mostrar Pareto
            print_pareto_set(result["pareto_set"])

            # Guardar resultados
            statistics_file = f"results/statistics/statistics_{modelo}_{instance_name}"
            assignments_file = f"results/assignments/assignments_{modelo}_{instance_name}"

            save_results_to_txt(
                statistics_filepath=statistics_file,
                assignments_filepath=assignments_file,
                instance_name=instance_name,
                stats=result["stats"],
                pareto_set=result["pareto_set"],
                model=modelo,
            )

            print(f"\nStatistics saved in: {statistics_file}")
            print(f"Assignments saved in: {assignments_file}")


if __name__ == "__main__":
    main()
