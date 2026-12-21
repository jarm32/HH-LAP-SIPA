# Ejecutar desde Code:
# python -m metaheuristics.run_hh_lap_sipa_v2
# Prueba corta:
# python -m metaheuristics.run_hh_lap_sipa_v2 --sizes 200 --max_iterations 2 --lap_solver scipy

import argparse
from pathlib import Path

from metaheuristics.scripts.hh_lap_sipa_v2 import run_hh_lap_sipa_v2
from tools.multiobjective_search import print_pareto_set, save_results_to_txt
from tools.evaluator import ObjectiveWeights
from tools.problem import load_instance


def main():
    parser = argparse.ArgumentParser(description="HH-LAP-SIPA V2")
    parser.add_argument("--sizes", nargs="+", type=int, default=[200, 1000])
    parser.add_argument("--instances", nargs="+", type=int, default=[0])
    parser.add_argument("--time_limit_seconds", type=float, default=300.0)
    parser.add_argument("--max_iterations", type=int, default=None)
    parser.add_argument("--lap_solver", choices=["lapjv", "scipy"], default="lapjv")
    parser.add_argument("--seed", type=int, default=1234)
    parser.add_argument("--results_dir", type=Path, default=Path("results"))
    args = parser.parse_args()

    modelo = "hh_lap_sipa_v2"
    weights = ObjectiveWeights(alpha=0.35, beta=0.35, gamma=0.20, delta=0.10)
    # Directorios resueltos respecto a Code, como los runners existentes.
    base_dir = Path(__file__).resolve().parents[1]
    results = args.results_dir
    if not results.is_absolute():
        results = base_dir / results

    statistics_dir = results / "statistics"
    assignments_dir = results / "assignments"
    statistics_dir.mkdir(parents=True, exist_ok=True)
    assignments_dir.mkdir(parents=True, exist_ok=True)

    for n_students in args.sizes:
        for j in args.instances:
            instance_path = base_dir / "inst_creator" / "output" / f"problem_instance_ext_{n_students}_{j}.txt"
            instance_name = instance_path.name
            problem = load_instance(str(instance_path))

            result = run_hh_lap_sipa_v2(
                problem=problem,
                weights=weights,
                time_limit_seconds=args.time_limit_seconds,
                max_iterations=args.max_iterations,
                max_pareto_size=None,
                base_seed=args.seed,
                placement_max_attempts=50,
                lap_solver=args.lap_solver,
                normalize_student_dist=True,
                normalize_supervision_dist=True,
                verbose=True,
            )

            print("\n=== STATS ===")
            for key, value in result["stats"].items():
                print(key, value)
            print_pareto_set(result["pareto_set"])

            statistics_file = statistics_dir / f"statistics_{modelo}_{instance_name}"
            assignments_file = assignments_dir / f"assignments_{modelo}_{instance_name}"
            save_results_to_txt(
                statistics_filepath=str(statistics_file),
                assignments_filepath=str(assignments_file),
                instance_name=instance_name,
                stats=result["stats"],
                pareto_set=result["pareto_set"],
                model=modelo,
            )
            print(f"\nStatistics saved in: {statistics_file}")
            print(f"Assignments saved in: {assignments_file}")


if __name__ == "__main__":
    main()
