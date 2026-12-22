# HH-LAP-SIPA V2: optimiza exclusivamente omega en la capa de supervisión.

from metaheuristics.scripts.hh_lap_sipa_v1_v2 import run_hh_lap_sipa_single_objective


def run_hh_lap_sipa_v2(problem, weights, time_limit_seconds=300.0, max_iterations=None, max_pareto_size=None, base_seed=None, 
                       # instancia del problema, pesos de los objetivos, límite de tiempo en segundos, número máximo de iteraciones, tamaño máximo del conjunto de Pareto, semilla base,
                       placement_max_attempts=50, lap_solver="lapjv", normalize_student_dist=True, normalize_supervision_dist=True, verbose=True):
                       # número máximo de intentos de colocación, solucionador LAP, normalización de la distancia del estudiante, normalización de la distancia de supervisión, modo detallado
    """
    Ejecuta HH-LAP-SIPA V2 usando la infraestructura común
    """
    return run_hh_lap_sipa_single_objective(
        problem=problem,
        weights=weights,
        supervision_objective="omega",
        time_limit_seconds=time_limit_seconds,
        max_iterations=max_iterations,
        max_pareto_size=max_pareto_size,
        base_seed=base_seed,
        placement_max_attempts=placement_max_attempts,
        lap_solver=lap_solver,
        normalize_student_dist=normalize_student_dist,
        normalize_supervision_dist=normalize_supervision_dist,
        verbose=verbose,
    )
