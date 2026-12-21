# Implementación común de HH-LAP-SIPA V1 y V2.
# V1: constructivo especializado en L.
# V2: distribución de cargas minimizando omega.
# Ambas versiones mantienen los LAP tau/eta y el Pareto multiobjetivo.

import random
import time
from numbers import Integral
import numpy as np

from metaheuristics.scripts.random_feasible_fixing import _preprocess, _choose_final_placements, RandomConstructionFailure, RandomFeasibilityError
from tools.evaluator import _compute_lbar_by_professor, _compute_omega
from tools.multiobjective_search import register_solution_in_pareto
from metaheuristics.scripts.hh_lap_sipa_v0 import (_build_supervision_cost_context, _lbar_for_professor, _professor_assignment_is_feasible, _selected_placements_are_structurally_feasible,
                                                   build_tau_matrix, build_eta_matrix, solve_lapjv_max, build_solution_from_lap_assignment)


def _check_deadline(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("HH-LAP-SIPA: deadline alcanzada")


def _generate_placements(problem, pre, rng, max_attempts, deadline):
                        # instancia del problema, preprocesado de dependencias y costes, generador aleatorio, número máximo de intentos, límite de tiempo
    """
    Genera P' reutilizando el preprocesado, sin asignar estudiantes
    """
    for _ in range(max_attempts):
        _check_deadline(deadline)
        try:
            selected = _choose_final_placements(problem, pre, rng, deadline=deadline)
        except RandomConstructionFailure:
            continue
        _check_deadline(deadline)
        if _selected_placements_are_structurally_feasible(problem, selected):
            return list(selected)
    raise RandomFeasibilityError("No feasible placement subset found")


# ---------------------------------------------------------------------
# V1: constructivo greedy orientado exclusivamente a L
# ---------------------------------------------------------------------

def assign_professors_lbar(problem, selected, rng, supervision_context, deadline=None):
                          # instancia del problema, subconjunto de plazas seleccionadas, generador aleatorio, contexto de costes de supervisión, límite de tiempo
    """
    Minimiza el incremento de Lbar_sum en cada asignación factible
    """
    order = list(selected)
    rng.shuffle(order)
    capacities = np.asarray(problem.prof_capacity, dtype=np.int64)
    loads = np.zeros(problem.n_professors, dtype=np.int64)
    placements_by_t = [[] for _ in range(problem.n_professors)]
    lbar_by_t = np.zeros(problem.n_professors, dtype=np.float64)
    cache_by_t = [{} for _ in range(problem.n_professors)]
    assignment = {}

    for j in order:
        _check_deadline(deadline)
        candidates = np.flatnonzero(loads < capacities)
        if candidates.size == 0:
            return None

        # Depende de la empresa de j, no de su identidad como plaza
        company = int(problem.placement_company[j])
        best_delta = float("inf")
        best = []

        for t in candidates:
            _check_deadline(deadline)
            t = int(t)
            cache = cache_by_t[t]
            if company not in cache:
                cache[company] = _lbar_for_professor(problem, supervision_context, placements_by_t[t] + [j])
            new_lbar = cache[company]
            delta = new_lbar - lbar_by_t[t]

            # Minimizar únicamente L: omega no interviene ni en el desempate
            if delta < best_delta - 1e-12:
                best_delta = delta
                best = [(t, new_lbar)]
            elif abs(delta - best_delta) <= 1e-12:
                best.append((t, new_lbar))

        chosen_t, chosen_lbar = rng.choice(best)
        assignment[j] = chosen_t
        loads[chosen_t] += 1
        placements_by_t[chosen_t].append(j)
        lbar_by_t[chosen_t] = chosen_lbar
        cache_by_t[chosen_t].clear()

    _check_deadline(deadline)
    if not _professor_assignment_is_feasible(problem, selected, assignment):
        return None
    return assignment


# ---------------------------------------------------------------------
# V2: distribución de cargas minimizando omega
# ---------------------------------------------------------------------

def compute_target_professor_loads(problem, deadline=None):
    """
    Obtiene las cargas enteras que minimizan std(Nt/Ct), con sum(Nt) = n_students y 0 <= Nt <= Ct.

    Para una media mu fija, minimizar sum((Nt/Ct - mu)**2) equivale a elegir los incrementos marginales
    más baratos. Cada incremento de n a n+1 tiene coste (2*n+1)/Ct**2 - 2*mu/Ct.

    Estos costes son rectas en mu; su orden solo cambia en los cruces. Se estudia un punto interior de cada intervalo de [0,1].
    Esto cubre las cargas óptimas salvo precisión numérica. Los profesores de igual capacidad se agrupan para reducir trabajo
    """
    _check_deadline(deadline)
    capacities = np.asarray(problem.prof_capacity, dtype=np.int64)
    n_required = int(problem.n_students)
    if capacities.size != problem.n_professors or not capacities.size or np.any(capacities <= 0):
        raise ValueError("Professor capacities must be positive")
    if n_required < 0 or n_required > int(capacities.sum()):
        raise ValueError("Insufficient professor capacity")
    if n_required == 0:
        return np.zeros_like(capacities)
    if n_required == int(capacities.sum()):
        return capacities.copy()

    # Una recta por (capacidad, nivel de carga), con multiplicidad
    # igual al número de profesores que tienen esa capacidad.
    groups, counts = np.unique(capacities, return_counts=True)
    cap = np.repeat(groups, groups)
    levels = np.concatenate([np.arange(c) for c in groups])
    multiplicities = np.repeat(counts, groups)
    ratio_increment = 1.0 / cap
    square_increment = (2.0 * levels + 1.0) / cap**2
    slopes = -2.0 * ratio_increment

    # Todos los puntos en los que puede cambiar el orden de los costes. No hay cruces entre rectas paralelas
    crossings = [0.0, 1.0]
    for i in range(len(cap) - 1):
        _check_deadline(deadline)
        diff = slopes[i] - slopes[i + 1:]
        mask = diff != 0
        points = (square_increment[i + 1:][mask] - square_increment[i]) / diff[mask]
        crossings.extend(points[(points > 0) & (points < 1)].tolist())
    boundaries = np.unique(crossings)

    best_variance = float("inf")
    best_take = None
    n_professors = problem.n_professors

    # Para cada intervalo, seleccionar N incrementos con menor coste.
    for left, right in zip(boundaries[:-1], boundaries[1:]):
        _check_deadline(deadline)
        mu = left + (right - left) / 2.0
        order = np.argsort(square_increment + mu * slopes, kind="stable")
        available = multiplicities[order]
        preceding = np.cumsum(available) - available
        take = np.minimum(available, np.maximum(n_required - preceding, 0))

        # Cada incremento aporta 1/Ct a sum(Nt/Ct) y
        # (2*n+1)/Ct**2 a sum((Nt/Ct)**2).
        mean = float(take @ ratio_increment[order]) / n_professors
        mean_square = float(take @ square_increment[order]) / n_professors
        variance = max(0.0, mean_square - mean**2)
        if variance < best_variance:
            best_variance = variance
            best_take = np.zeros(len(cap), dtype=np.int64)
            best_take[order] = take

    # Reconstruir las cargas individuales a partir de los incrementos.
    # En cada grupo se asignan primero los niveles menores.
    loads = np.zeros_like(capacities)
    for c in groups:
        _check_deadline(deadline)
        indices = np.flatnonzero(capacities == c)
        for amount in best_take[cap == c]:
            loads[indices[:int(amount)]] += 1

    if int(loads.sum()) != n_required or np.any(loads > capacities):
        raise RuntimeError("Invalid target professor loads")

    return loads


def assign_professors_omega(problem, selected, target_loads, rng, deadline=None):
    """
    Construye una asignación con las cargas objetivo. Las plazas se
    reparten aleatoriamente porque omega no depende de la empresa.
    Se permutan cargas entre profesores de igual capacidad sin cambiar omega.
    """
    _check_deadline(deadline)
    capacities = np.asarray(problem.prof_capacity, dtype=np.int64)
    loads = np.asarray(target_loads, dtype=np.int64).copy()
    if loads.shape != capacities.shape or np.any(loads < 0) or np.any(loads > capacities):
        return None
    if int(loads.sum()) != len(selected):
        return None

    for c in np.unique(capacities):
        _check_deadline(deadline)
        indices = np.flatnonzero(capacities == c).tolist()
        group_loads = [int(loads[t]) for t in indices]
        rng.shuffle(group_loads)
        loads[indices] = group_loads

    placements = list(selected)
    rng.shuffle(placements)
    professors = np.repeat(np.arange(problem.n_professors), loads)
    assignment = {j: int(t) for j, t in zip(placements, professors)}
    _check_deadline(deadline)
    if not _professor_assignment_is_feasible(problem, selected, assignment):
        return None
    return assignment


# ---------------------------------------------------------------------
# Ejecución común: selección factible, dos LAP y Pareto
# ---------------------------------------------------------------------

def run_hh_lap_sipa_single_objective(
    problem, weights, supervision_objective,
    time_limit_seconds=300.0, max_iterations=None, max_pareto_size=None,
    base_seed=None, placement_max_attempts=50, lap_solver="lapjv",
    normalize_student_dist=True, normalize_supervision_dist=True,
    verbose=True,
):
    """Ejecuta V1 (lbar) o V2 (omega), evaluando los cuatro objetivos."""
    if supervision_objective not in ("lbar", "omega"):
        raise ValueError("Unknown supervision objective")
    if not np.isfinite(time_limit_seconds) or time_limit_seconds <= 0:
        raise ValueError("time_limit_seconds must be finite and > 0")
    for name, value in (("max_iterations", max_iterations),
                        ("max_pareto_size", max_pareto_size),
                        ("placement_max_attempts", placement_max_attempts)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, Integral) or value <= 0):
            raise ValueError(f"{name} must be a positive integer")
    if placement_max_attempts is None:
        raise ValueError("placement_max_attempts is required")
    if lap_solver not in ("lapjv", "scipy"):
        raise ValueError("Unknown LAP solver")
    if not all(np.isfinite(w) for w in (weights.alpha, weights.beta, weights.gamma, weights.delta)):
        raise ValueError("Objective weights must be finite")
    weights.validate()

    capacities = np.asarray(problem.prof_capacity)
    if capacities.size != problem.n_professors or not capacities.size or np.any(capacities <= 0):
        raise ValueError("Professor capacities must be positive")
    if capacities.sum() < problem.n_students:
        raise ValueError("Insufficient professor capacity")

    start = time.monotonic()
    deadline = start + time_limit_seconds
    pareto_set = []
    stats = {
        "iterations": 0, "generated_subsets": 0, "generation_failures": 0,
        "professor_assignment_failures": 0, "lap_tau_solutions": 0,
        "lap_eta_solutions": 0, "feasible_solutions": 0,
        "invalid_solutions": 0, "inserted_into_pareto": 0,
        "timeouts": 0, "pareto_registration_seconds": 0.0,
        "supervision_preprocessing_seconds": 0.0,
    }
    stop_reason = "max_iterations"
    target_loads = None

    try:
        # Preprocesado de dependencias y costes de los LAP una vez por ejecución.
        pre = _preprocess(problem)
        _check_deadline(deadline)
        all_placements = list(range(problem.n_placements))
        tau_all = build_tau_matrix(problem, all_placements, normalize_student_dist)
        _check_deadline(deadline)
        eta_all = build_eta_matrix(problem, all_placements)
        students = np.arange(problem.n_students, dtype=np.intp)
        _check_deadline(deadline)

        # Preparar solo lo necesario para el objetivo de supervisión.
        t0 = time.monotonic()
        context = None
        if supervision_objective == "lbar":
            context = _build_supervision_cost_context(problem, normalize_supervision_dist)
        else:
            target_loads = compute_target_professor_loads(problem, deadline)
            stats["target_omega"] = float(np.std(target_loads / capacities))
            stats["target_professor_loads"] = target_loads.tolist()
        stats["supervision_preprocessing_seconds"] = time.monotonic() - t0

        while max_iterations is None or stats["iterations"] < max_iterations:
            _check_deadline(deadline)
            iteration = stats["iterations"] + 1
            seed = None if base_seed is None else base_seed + iteration - 1
            # Reproducibilidad como V0: generadores separados para P' y profesores.
            rng = random.Random(seed)
            stats["iterations"] = iteration
            try:
                selected = _generate_placements(
                    problem, pre, random.Random(seed), placement_max_attempts, deadline
                )
            except RandomFeasibilityError:
                stats["generation_failures"] += 1
                continue
            stats["generated_subsets"] += 1

            if supervision_objective == "lbar":
                assignment = assign_professors_lbar(problem, selected, rng, context, deadline)
            else:
                assignment = assign_professors_omega(problem, selected, target_loads, rng, deadline)

            if assignment is None:
                stats["professor_assignment_failures"] += 1
                continue

            # Dos LAP con el mismo P' y la misma asignación de profesores.
            # L y omega son idénticos para ambas soluciones.
            supervision_eval = None

            for objective, benefits_all in (("tau", tau_all), ("eta", eta_all)):
                _check_deadline(deadline)
                lap_assignment = solve_lapjv_max(benefits_all[:, selected], solver=lap_solver, deadline=deadline)
                _check_deadline(deadline)
                sol = build_solution_from_lap_assignment(problem, selected, assignment, lap_assignment)
                if sol is None or not sol.validate():
                    stats["invalid_solutions"] += 1
                    continue
                _check_deadline(deadline)

                # Evaluación multiobjetivo completa, sin duplicar la supervisión.
                if supervision_eval is None:
                    lbar_by_t = _compute_lbar_by_professor(sol, normalize_supervision_dist)
                    supervision_eval = (lbar_by_t, float(sum(lbar_by_t)), _compute_omega(sol))

                lbar_by_t, lbar_sum, omega = supervision_eval
                placements = np.asarray(sol.student_to_placement, dtype=np.intp)
                evaluation = {
                    "valid": True,
                    "components": {
                        "tau_sum": float(np.sum(tau_all[students, placements])),
                        "eta_sum": float(np.sum(eta_all[students, placements])),
                        "lbar_sum": lbar_sum,
                        "omega": omega,
                    },
                    "details": {"lbar_by_professor": list(lbar_by_t)},
                }

                _check_deadline(deadline)
                registration_start = time.monotonic()
                reg = register_solution_in_pareto(
                    sol=sol, pareto_set=pareto_set, iteration=iteration,
                    seed=seed, weights=weights, max_pareto_size=max_pareto_size,
                    normalize_student_dist=normalize_student_dist,
                    normalize_supervision_dist=normalize_supervision_dist,
                    precomputed_multi_eval=evaluation,
                )
                stats["pareto_registration_seconds"] += time.monotonic() - registration_start
                if not reg["valid"]:
                    stats["invalid_solutions"] += 1
                    continue
                pareto_set = reg["pareto_set"]
                stats["feasible_solutions"] += 1
                stats[f"lap_{objective}_solutions"] += 1
                stats["inserted_into_pareto"] += int(reg["was_inserted"])

            if verbose and iteration % 10 == 0:
                print(f"[it={iteration}] subsets={stats['generated_subsets']} "
                      f"feasible={stats['feasible_solutions']} pareto_size={len(pareto_set)}")

    except TimeoutError:
        stats["timeouts"] += 1
        stop_reason = "deadline"

    elapsed = time.monotonic() - start
    if elapsed >= time_limit_seconds:
        stop_reason = "deadline"
        stats["timeouts"] = max(1, stats["timeouts"])
    stats.update({
        "supervision_objective": supervision_objective,
        "generated": stats["generated_subsets"],
        "feasible": stats["feasible_solutions"],
        "failures": stats["generation_failures"] + stats["professor_assignment_failures"] + stats["invalid_solutions"],
        "pareto_candidates": stats["feasible_solutions"],
        "pareto_size": len(pareto_set),
        "elapsed_seconds": elapsed,
        "deadline_overrun_seconds": max(0.0, elapsed - time_limit_seconds),
        "stop_reason": stop_reason,
        "lap_solver": lap_solver,
        "time_limit_seconds": time_limit_seconds,
        "max_iterations": max_iterations,
    })
    return {"pareto_set": pareto_set, "stats": stats}
