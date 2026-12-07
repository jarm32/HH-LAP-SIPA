# Implementación de un GRASP multiobjetivo para el problema SIPA mediante:
# - Constructivos greedy-randomized secuenciales con RCL independientes.
# - Control anticipado de factibilidad y fallbacks independientes por capa.
# - Búsqueda local first improvement mediante tres vecindarios (N1, N2 y N3).
# - Evaluaciones incrementales y reutilización de los pesos constructivos.
# - Distribución del presupuesto temporal entre las fases de cada iteración.
# - Registro configurable de soluciones constructivas e intermedias en Pareto.

# --------------------------------------------------
# Imports
# --------------------------------------------------
import random
import time
from itertools import combinations
import numpy as np
from bisect import bisect_right

from metaheuristics.scripts.random_feasible_fixing import (_assign_professors_with_repair, generate_random_student_feasible_fixing)
from tools.evaluator import evaluate_solution_scalar, _prim_mst_length
from tools.multiobjective_search import register_solution_in_pareto
from tools.solution import Solution


# --------------------------------------------------
# Utilidades internas
# --------------------------------------------------

def _minmax_normalize_rows(a): # matriz numpy de n filas y m columnas
    """
    Normaliza la matriz fila a fila a [0,1]. Si una fila es constante, la deja a 0
    """
    # Inicialización (cálculo de mínimos y máximos por fila)
    mins = a.min(axis=1, keepdims=True)
    maxs = a.max(axis=1, keepdims=True)
    denom = maxs - mins
    out = np.zeros_like(a, dtype=np.float64)

    mask = denom[:, 0] > 1e-12 # Evitar división por cero
    out[mask] = (a[mask] - mins[mask]) / denom[mask] # Normalización
    return out # matriz inicial normalizada fila a fila (por estudiante) en rango [0,1]


def _precompute_greedy_matrix(problem, normalize_student_dist = True, tau_weight = 0.5, eta_weight = 0.5, precomputed_components=None): 
                             # instancia del problema, booleano para normalizar distancias estudiante-empresa, peso tau, peso eta, matrices tau y eta precalculadas (si hay)
    """
    Precalcula para cada par (estudiante i, plaza j) las utilidades 
    (tau_ij, eta_ij, g_ij = tau_weight * tau_ij + eta_weight * eta_ij) para acelerar el constructivo (greedy-randomized)
    """
    # Reutilizar las matrices tau y eta si ya están precalculadas
    if precomputed_components is not None:
        tau_matrix, eta_matrix = precomputed_components
        g_matrix = (tau_weight * tau_matrix + eta_weight * eta_matrix)
        return tau_matrix, eta_matrix, g_matrix

    # Extracción de datos (datos del problema a arrays)
    placement_company = np.asarray(problem.placement_company, dtype=np.int64)          # [P]
    Phi = np.asarray(problem.placement_comp_needs, dtype=np.float64)                   # [P, C]
    Theta = np.asarray(problem.student_pref, dtype=np.float64)                         # [S, C]
    Psi = np.asarray(problem.student_dev, dtype=np.float64)                            # [S, C]
    w_dist = np.asarray(problem.student_w_distance, dtype=np.float64)[:, None]         # [S, 1]
    w_dev = np.asarray(problem.student_w_dev, dtype=np.float64)[:, None]               # [S, 1]

    # Distancia estudiante -> empresa cada plaza
    dist = np.asarray(problem.student_company_dist, dtype=np.float64)                  # [S, B]
    dist_norm = _minmax_normalize_rows(dist) if normalize_student_dist else dist       # [S, B]
    dist_by_placement = dist_norm[:, placement_company]                                # [S, P]

    # Afinidades estudiante-plaza por preferencias y desviaciones
    pref_match = Theta @ Phi.T # pref_match[i, j] = Theta_i · Phi_j                    # [S, P]
    comp_match = Psi @ Phi.T # comp_match[i, j] = Psi_i · Phi_j                        # [S, P]

    # Construcción de objetivos greedy (tau, eta) y su combinación g para cada par (i,j)
    tau_matrix = w_dist * (1.0 - dist_by_placement) + w_dev * pref_match               # [S, P] --> utilidad del estudiante por la plaza según distancia y preferencias
    eta_matrix = comp_match                                                            # [S, P] --> utilidad de la empresa por el estudiante según compatibilidad
    g_matrix = tau_weight * tau_matrix + eta_weight * eta_matrix                       # [S, P]

    return tau_matrix, eta_matrix, g_matrix # matrices de tamaño [n_students, n_placements] con los valores precalculados (tau, eta, g) para cada par (i,j)


def _preprocess_dependencies(problem): #instancia del problema
    """
    Preprocesa dependencias para: saber si una plaza pertenece a algún bloque, 
    mapear plaza -> bloque y conocer tamaños de bloque
    """
    # Inicialización
    placement_to_block = [-1] * problem.n_placements
    dep_blocks = []

    # Procesamiento de dependencias
    for b, dep in enumerate(problem.dependencies):
        block = list(dep)
        dep_blocks.append(block)
        for j in block:
            placement_to_block[j] = b

    return {
        "placement_to_block": placement_to_block,  # j -> id bloque o -1
        "dep_blocks": dep_blocks,                  # lista de bloques
    } # diccionario con mapping plaza -> bloque y lista de bloques (bloque = lista de plazas)


def _copy_solution(sol): # solución del problema
    """
    Duplica la solución para no modificar la original
    """
    new_sol = Solution(sol.problem)
    new_sol.student_to_placement = list(sol.student_to_placement)
    new_sol.placement_to_professor = list(sol.placement_to_professor)
    new_sol.company_load = list(sol.company_load)
    new_sol.professor_load = list(sol.professor_load)
    new_sol.placement_filled = list(sol.placement_filled)
    return new_sol # copia independiente de la solución


def _reset_professor_assignment(sol): # solución del problema
    """
    Elimina la asignación plaza -> profesor para recalcularla
    """
    sol.placement_to_professor = [-1] * sol.problem.n_placements
    sol.professor_load = [0] * sol.problem.n_professors


def _build_supervision_cost_context(problem, normalize_supervision_dist=True):
                                    # instancia del problema, booleano para normalizar distancias de supervisión
    """
    Prepara el vector centro-empresa y la matriz empresa-empresa (para reutilizarlos),
    aplicando una normalización min-max global si corresponde
    """
    # Extracción de las distancias de supervisión
    center_company = np.asarray(problem.center_company_dist, dtype=np.float64)
    company_company = np.asarray(problem.company_company_dist, dtype=np.float64)

    # Normalización global de las distancias
    if normalize_supervision_dist:
        dmin = float(min(center_company.min(), company_company.min()))
        dmax = float(max(center_company.max(), company_company.max()))

        if dmax > dmin:
            center_company = (center_company - dmin) / (dmax - dmin)
            company_company = (company_company - dmin) / (dmax - dmin)
        else:
            center_company = np.zeros_like(center_company)
            company_company = np.zeros_like(company_company)

    return center_company, company_company


def _lbar_for_professor(problem, context, placements):
                        # instancia del problema, distancias de supervisión precalculadas, plazas supervisadas por el profesor
    """
    Calcula la dispersión media de supervisión de un profesor
    mediante la longitud del MST dividida por su número de plazas.

    Cuando se evalúe asignar una plaza a un profesor, solo cambiará
    la dispersión de ese profesor
    """
    # Número de plazas supervisadas
    nt = len(placements)
    if nt == 0:
        return 0.0

    # Distancias de supervisión precalculadas y empresas de las plazas supervisadas
    center_company, company_company = context
    companies = [int(problem.placement_company[j]) for j in placements]

    # Función de distancia entre los nodos del grafo (0 centro educativo, 1... plazas)
    def dist(a, b):
        if a == 0 and b == 0:
            return 0.0
        if a == 0:
            return float(center_company[companies[b - 1]])
        if b == 0:
            return float(center_company[companies[a - 1]])
        return float(company_company[companies[a - 1], companies[b - 1]])

    # Longitud del árbol de expansión mínimo
    lt = _prim_mst_length(nt + 1, dist)
    return lt / nt


def _candidate_omega_deltas(professor_load, capacities, candidate_indices):
                            # cargas actuales de los profesores, capacidades docentes, índices de los profesores candidatos
    """
    Calcula la variación de omega al asignar una plaza a cada profesor candidato
    """
    # Proporciones actuales de carga
    ratios = np.asarray(professor_load, dtype=np.float64) / capacities
    n = ratios.size

    # Desviaciones respecto a la media y varianza actual
    centered = ratios - ratios.mean()
    variance = np.mean(centered ** 2)

    # Incremento de la proporción de carga de cada candidato
    increments = 1.0 / capacities[candidate_indices]

    # Varianzas hipotéticas tras asignar una plaza a cada candidato
    new_variances = (variance + 2.0 * increments * centered[candidate_indices] / n + increments ** 2 * (n - 1) / n ** 2)

    # Nuevos valores de omega
    new_omegas = np.sqrt(np.maximum(new_variances, 0.0))

    # Recalcular casos casi nulos para evitar cancelación numérica
    for idx in np.flatnonzero(new_variances < 1e-12):
        t = candidate_indices[idx]
        new_ratios = ratios.copy()
        new_ratios[t] = (professor_load[t] + 1) / capacities[t]
        new_omegas[idx] = np.std(new_ratios)

    # Variación de omega para cada profesor candidato
    return new_omegas - np.sqrt(variance)


def _assign_professors_grasp(problem, sol, rng, mu, alpha_rcl_supervision, normalize_supervision_dist=True, supervision_context=None, deadline=None):
                             # instancia del problema, solución con estudiantes asignados, generador aleatorio, peso de dispersión,
                             # parámetro RCL de supervisión, booleano de normalización, distancias precalculadas, tiempo límite absoluto
    """
    Asigna un profesor a cada plaza ocupada mediante un constructivo
    greedy-randomized basado en las variaciones de dispersión y equilibrio.

    Devuelve True si completa la asignación y False si no es posible
    """
    # Validaciones iniciales
    if not 0.0 <= mu <= 1.0 or not 0.0 <= alpha_rcl_supervision <= 1.0:
        raise ValueError("Invalid supervision GRASP weights or RCL")
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("GRASP: deadline de supervision alcanzada")

    # Obtener las plazas ocupadas y capacidades docentes
    order = [j for j in range(problem.n_placements) if sol.placement_filled[j]]
    capacities = np.asarray(problem.prof_capacity, dtype=np.float64)
    n = problem.n_professors

    # Validaciones de factibilidad
    if n == 0 or np.any(capacities <= 0):
        raise ValueError("GRASP: supervision requires positive professor capacities")
    if len(order) > capacities.sum():
        return False

    # Distancias de supervisión
    context = supervision_context
    if context is None:
        context = _build_supervision_cost_context(problem, normalize_supervision_dist)

    # Estructuras auxiliares de construcción
    rng.shuffle(order)
    professor_assignment = [-1] * problem.n_placements
    professor_load = np.zeros(n, dtype=np.int64)
    placements_by_professor = [[] for _ in range(n)]
    lbar_by_professor = np.zeros(n, dtype=np.float64)
    lbar_cache = [{} for _ in range(n)] # Caché de dispersión por profesor y empresa candidata

    # Constructivo plaza-profesor
    for j in order:
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("GRASP: deadline de supervision alcanzada")

        # Profesores con capacidad disponible
        candidates = np.flatnonzero(professor_load < capacities)
        if candidates.size == 0:
            return False

        # Variaciones de omega para todos los profesores candidatos
        delta_omega = _candidate_omega_deltas(professor_load, capacities, candidates)

        # Cálculo de la dispersión lbar para cada profesor candidato si se le asigna la plaza j
        company = int(problem.placement_company[j])
        new_lbars = np.empty(candidates.size, dtype=np.float64)
        for idx, t in enumerate(candidates):
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("GRASP: deadline de supervision alcanzada")

            # Dispersión del profesor candidato
            cache = lbar_cache[t]
            if company not in cache:
                cache[company] = _lbar_for_professor(problem, context, placements_by_professor[t] + [j])
            new_lbars[idx] = cache[company]

        # Coste greedy incremental de supervisión
        costs = (mu * (new_lbars - lbar_by_professor[candidates]) / n + (1.0 - mu) * delta_omega)

        # Construcción de la RCL de supervisión (minimización)
        h_min, h_max = float(costs.min()), float(costs.max())
        threshold = (h_max if alpha_rcl_supervision == 1.0 else h_min + alpha_rcl_supervision * (h_max - h_min))
        rcl_indices = np.flatnonzero(costs <= threshold)

        # Selección aleatoria de un profesor de la RCL
        chosen_idx = int(rng.choice(rcl_indices))
        t = int(candidates[chosen_idx])

        # Aplicar la asignación elegida
        professor_assignment[j] = t
        professor_load[t] += 1
        placements_by_professor[t].append(j)
        lbar_by_professor[t] = new_lbars[chosen_idx]

        # Vaciar la caché del profesor cuya asignación ha cambiado
        lbar_cache[t].clear()

    # Comprobar el tiempo antes de guardar la asignación
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("GRASP: deadline de supervision alcanzada")

    # Guardar la asignación completa en la solución
    sol.placement_to_professor = professor_assignment
    sol.professor_load = professor_load.tolist()
    return True


def _build_student_solution(problem, assignments, deadline=None):
                            # instancia del problema, vector student_to_placement, tiempo límite
    """
    Construye una solución parcial factible respecto a la
    asignación estudiante-plaza, sin asignar profesores.

    Devuelve None si la asignación estudiante-plaza no es válida
    """
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("GRASP: deadline alcanzada")

    # Validaciones básicas
    if len(assignments) != problem.n_students:
        return None
    if any(j < 0 or j >= problem.n_placements for j in assignments):
        return None
    if len(set(assignments)) != len(assignments):
        return None

    # Inicialización de la solución
    sol = Solution(problem)

    # Cargar student_to_placement
    for i, j in enumerate(assignments):
        sol.student_to_placement[i] = j
        sol.placement_filled[j] = True
        k = problem.placement_company[j]
        sol.company_load[k] += 1

    # Comprobar cuotas empresariales
    for k in range(problem.n_companies):
        if sol.company_load[k] < problem.company_min[k]:
            return None
        if sol.company_load[k] > problem.company_max[k]:
            return None

    # Comprobar dependencias
    if not sol.dependencies_ok():
        return None

    return sol


def _swap_student_placements(sol, i1, i2):
                            # solución factible, índices de los estudiantes
    """
    Intercambia las plazas de dos estudiantes de una solución factible,
    manteniendo intacta la asignación plaza-profesor. Modifica sol
    directamente y devuelve True si aplica el movimiento
    """
    p = sol.problem

    # Validar índices de estudiantes
    if i1 == i2 or not (0 <= i1 < p.n_students and 0 <= i2 < p.n_students):
        return False

    # Obtener las plazas actuales de ambos estudiantes
    j1 = sol.student_to_placement[i1]
    j2 = sol.student_to_placement[i2]

    if j1 == j2 or not (0 <= j1 < p.n_placements and 0 <= j2 < p.n_placements): # Comprobar que son plazas distintas y válidas
        return False
    if not sol.placement_filled[j1] or not sol.placement_filled[j2]: # Comprobar que ambas plazas están ocupadas
        return False

    # Intercambiar exclusivamente las asignaciones estudiante-plaza
    sol.student_to_placement[i1], sol.student_to_placement[i2] = j2, j1
    return True


def _move_placement_professor(sol, j, t_new):
                             # solución factible, plaza, nuevo profesor
    """
    Cambia el profesor de una plaza ocupada, manteniendo intacta
    la asignación estudiante-plaza. Modifica sol directamente y 
    devuelve True si aplica el movimiento
    """
    p = sol.problem

    # Validar índices de plaza y profesor
    if not (0 <= j < p.n_placements and 0 <= t_new < p.n_professors):
        return False
    if not sol.placement_filled[j]:
        return False

    # Obtener el profesor actual
    t_old = sol.placement_to_professor[j]

    
    if not 0 <= t_old < p.n_professors or t_old == t_new: # Comprobar que el profesor actual es válido y distinto del nuevo
        return False 
    if sol.professor_load[t_new] >= p.prof_capacity[t_new]: # Comprobar capacidad disponible del nuevo profesor
        return False
    if sol.professor_load[t_old] <= 0: # Comprobar que la carga del profesor original es positiva
        return False

    # Modificar exclusivamente la asignación de supervisión
    sol.placement_to_professor[j] = t_new

    # Actualizar cargas docentes
    sol.professor_load[t_old] -= 1
    sol.professor_load[t_new] += 1
    return True


def _swap_placement_professors(sol, j1, j2):
                             # solución factible, índices de las plazas
    """
    Intercambia los profesores de dos plazas ocupadas, manteniendo intacta
    la asignación estudiante-plaza y las cargas docentes. Modifica sol directamente
    y devuelve True si aplica el movimiento
    """
    p = sol.problem

    if j1 == j2 or not (0 <= j1 < p.n_placements and 0 <= j2 < p.n_placements): # Validar índices de plazas
        return False    
    if not sol.placement_filled[j1] or not sol.placement_filled[j2]: # Comprobar que ambas plazas están ocupadas
        return False

    # Obtener los profesores actuales
    t1 = sol.placement_to_professor[j1]
    t2 = sol.placement_to_professor[j2]

    # Comprobar que los profesores son válidos y distintos
    if t1 == t2 or not (0 <= t1 < p.n_professors and 0 <= t2 < p.n_professors):
        return False

    # Intercambiar exclusivamente los profesores de ambas plazas
    sol.placement_to_professor[j1], sol.placement_to_professor[j2] = t2, t1
    return True


def _is_candidate_locally_feasible(problem, j, company_load, used_placements, remaining_students, dep_data, current_open_block, remaining_in_open_block, remaining_min, total_remaining_min):
                                  # instancia del problema, plaza candidata, carga actual por empresa, vector de plazas usadas, nº de estudiantes pendientes de asignar, datos de dependencias (preprocesado),
                                  # bloque de dependencia abierto (si hay), plazas pendientes del bloque abierto, vector de cuotas mínimas pendientes por empresa, suma total de mínimos pendientes
    """
    Determina si una plaza j puede elegirse en el constructivo sin romper factibilidad: True si es factible, False si no lo es.
    Se comprueba:
    - Plaza no ocupada.
    - Cuota máxima de empresa.
    - Finalización de bloques de dependencias.
    - Disponibilidad de estudiantes para satisfacer las cuotas mínimas pendientes.
    """
    # Plaza no usada
    if used_placements[j]:
        return False

    # Inicializar datos
    placement_to_block = dep_data["placement_to_block"]
    dep_blocks = dep_data["dep_blocks"]
    k = int(problem.placement_company[j])
    block_id = placement_to_block[j]

    # Compromiso de plazas a cubrir
    if current_open_block is not None: # Hay que completar el bloque abierto antes de seguir
        if block_id != current_open_block:
            return False
        if j not in remaining_in_open_block:
            return False

        # Plazas pendientes del bloque, incluida la candidata
        committed = len(remaining_in_open_block)

    elif block_id != -1: # Apertura de un nuevo bloque de dependencias
        committed = len(dep_blocks[block_id])

    else: # Plaza independiente        
        committed = 1

    # Comprobar cuota máxima de empresa
    if company_load[k] + committed > int(problem.company_max[k]):
        return False

    # Comprobar que hay suficientes estudiantes para completar las plazas comprometidas
    if committed > remaining_students:
        return False

    # Control anticipado de cuotas mínimas y dependencias
    required_students = (total_remaining_min + max(0, committed - remaining_min[k]))
    if required_students > remaining_students:
        return False

    return True


def _choose_rcl_pair(unassigned_students, feasible_placements, g_matrix, alpha_rcl, rng):
                    # alumnos y plazas factibles, matriz g precalculada (g(i,j)), parámetro de control de la RCL, random
    """
    Construye la RCL y selecciona aleatoriamente una pareja estudiante-plaza 
    mediante muestreo por rechazo acotado (para evitar construirla explícitamente 
    cuando sea posible). Si no se puede, se construye la RCL y se elige como
    se hace tradicionalmente.

    alpha_rcl ∈ [0,1]; menor --> más greedy, mayor --> más aleatorio
    """
    if not unassigned_students or not feasible_placements:
        return None

    # Calcular scores y umbral
    scores = g_matrix[np.ix_(unassigned_students, feasible_placements)]
    g_max, g_min = float(scores.max()), float(scores.min()) 
    threshold = g_max - alpha_rcl * (g_max - g_min)

    # Representación unidimensional de las parejas factibles
    flat_scores = scores.ravel()
    n_pairs = flat_scores.size
    n_placements = len(feasible_placements)

    # Muestreo por rechazo acotado
    for _ in range(32): # prueba de 32
        flat_idx = rng.randrange(n_pairs)

        # Comprobar si la pareja pertenece a la RCL
        if flat_scores[flat_idx] >= threshold:
            row, col = divmod(flat_idx, n_placements)
            return unassigned_students[row], feasible_placements[col]
    
    # Construcción explícita de la RCL si el muestreo no ha tenido éxito
    rcl_indices = np.flatnonzero(flat_scores >= threshold)
    if rcl_indices.size == 0:
        return None

    # Selección aleatoria de una pareja
    flat_idx = int(rng.choice(rcl_indices))
    row, col = divmod(flat_idx, len(feasible_placements))
    return unassigned_students[row], feasible_placements[col]


# --------------------------------------------------
# Constructivo GRASP
# --------------------------------------------------

def _construct_grasp_students(problem, rng, alpha_rcl=0.3, normalize_student_dist=True, max_attempts=50, deadline=None, tau_weight=0.5, eta_weight=0.5, precomputed_components=None):
                              # instancia del problema, generador aleatorio, parámetro RCL, normalización de distancias, máximo de intentos, tiempo límite absoluto, pesos tau y eta, matrices tau y eta precalculadas
    """
    Construye una asignación estudiante-plaza factible mediante un procedimiento greedy-randomized.

    Reintenta la construcción hasta obtener una asignación
    factible, agotar los intentos o alcanzar el límite temporal
    """
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("GRASP: deadline constructiva alcanzada")
    
    # Validación e inicialización general (acelerar constructivo)
    if not (0.0 <= alpha_rcl <= 1.0): 
        raise ValueError(f"alpha_rcl must be in [0,1], got {alpha_rcl}") # Validar rango de alpha_rcl
    
    _, _, g_matrix = _precompute_greedy_matrix(problem, normalize_student_dist=normalize_student_dist, tau_weight=tau_weight, eta_weight=eta_weight, precomputed_components=precomputed_components) # Precalcular matriz g para acelerar el constructivo
    dep_data = _preprocess_dependencies(problem) # Preprocesar dependencias
    placement_to_block = dep_data["placement_to_block"]
    dep_blocks = dep_data["dep_blocks"]

    # Reintentos completos de construcción
    for _ in range(max_attempts):
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("GRASP: deadline constructiva alcanzada")
        
        # Estado inicial de un intento
        assignments = [-1] * problem.n_students
        used_placements = [False] * problem.n_placements
        company_load = [0] * problem.n_companies
        unassigned_students = list(range(problem.n_students))
        rng.shuffle(unassigned_students)
        remaining_min = [int(q) for q in problem.company_min]
        total_remaining_min = sum(remaining_min)

        # Estado auxiliar para dependencias
        current_open_block = None
        remaining_in_open_block = set()

        success = True

        # Bucle principal de construcción --> Cada vuelta de este bucle añade una nueva asignación estudiante–plaza a la solución
        while unassigned_students:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("GRASP: deadline constructiva alcanzada")

            # Determinar qué plazas se pueden considerar en este momento
            if current_open_block is not None:
                candidate_placements = list(remaining_in_open_block) # Si hay un bloque de dependencia abierto, solo se puede elegir entre las plazas que faltan de ese bloque
            else:
                candidate_placements = [j for j in range(problem.n_placements) if not used_placements[j]] # Si no hay bloque abierto, se pueden considerar todas las plazas no usadas

            remaining_students = len(unassigned_students)

            # Filtrar plazas localmente factibles
            feasible_placements = [j for j in candidate_placements if _is_candidate_locally_feasible(problem=problem, j=j, company_load=company_load, used_placements=used_placements,
                                                                                                     remaining_students=remaining_students, dep_data=dep_data, current_open_block=current_open_block,
                                                                                                     remaining_in_open_block=remaining_in_open_block, remaining_min=remaining_min, total_remaining_min=total_remaining_min)]
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("GRASP: deadline constructiva alcanzada")

            # Construcción de la RCL y selección de una pareja
            selected_pair = _choose_rcl_pair(unassigned_students, feasible_placements, g_matrix, alpha_rcl, rng)
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("GRASP: deadline constructiva alcanzada")

            if selected_pair is None:
                success = False
                break

            i_sel, j_sel = selected_pair

            # Aplicar la asignación elegida (actualiza el estado de la construcción)
            assignments[i_sel] = j_sel
            used_placements[j_sel] = True
            k = int(problem.placement_company[j_sel])
            company_load[k] += 1
            unassigned_students.remove(i_sel)

            # Actualizar los mínimos pendientes de cubrir
            if remaining_min[k] > 0:
                remaining_min[k] -= 1
                total_remaining_min -= 1

            # Actualiza el estado de dependencias --> bloque nuevo = se inicializa el seguimiento de ese bloque; bloque abierto = se marca esa plaza como completada dentro del bloque; se completa un bloque = se cierra
            block_id = placement_to_block[j_sel]
            if current_open_block is None and block_id != -1:
                current_open_block = block_id
                remaining_in_open_block = set(dep_blocks[block_id])
            
            if current_open_block is not None and j_sel in remaining_in_open_block:
                remaining_in_open_block.remove(j_sel)
                if not remaining_in_open_block:
                    current_open_block = None
                    remaining_in_open_block = set()

        if not success:
            continue

        # Construcción y validación de la solución parcial estudiante-plaza
        sol = _build_student_solution(problem, assignments, deadline=deadline)        
        if sol is not None: # Comprobar si el intento ha terminado con éxito --> si no, se reintenta desde cero
            return sol # solución parcial factible respecto a la asignación estudiante-plaza, pendiente de supervisión

    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("GRASP: deadline constructiva alcanzada")
    
    # Fallo final tras agotar intentos
    raise ValueError(f"Failed to construct a feasible GRASP student assignment after {max_attempts} attempts")


def construct_grasp_solution(problem, alpha_rcl=0.3, seed=None, normalize_student_dist=True, max_attempts=50, deadline=None, tau_weight=0.5, eta_weight=0.5, precomputed_components=None, 
                             # instancia del problema, parámetro RCL estudiante-plaza, semilla, normalización de distancias, máximo de intentos, tiempo límite absoluto, pesos tau y eta, matrices precalculadas,
                             supervision_mu=None, alpha_rcl_supervision=0.3, normalize_supervision_dist=True, supervision_context=None):
                             # peso de dispersión, parámetro RCL plaza-profesor, normalización y distancias precalculadas
    """
    Construye una solución completa mediante los dos constructivos greedy-randomized secuenciales
    """
    # Inicialización
    rng = random.Random(seed)

    # Generar mu si no se ha proporcionado
    if supervision_mu is None:
        supervision_mu = rng.random()
    if not 0.0 <= supervision_mu <= 1.0 or not 0.0 <= alpha_rcl_supervision <= 1.0:
        raise ValueError("Invalid supervision GRASP weights or RCL")

    # Constructivo estudiante-plaza
    sol = _construct_grasp_students(problem, rng, alpha_rcl=alpha_rcl, normalize_student_dist=normalize_student_dist, max_attempts=max_attempts, deadline=deadline, 
                                    tau_weight=tau_weight, eta_weight=eta_weight, precomputed_components=precomputed_components)

    # Constructivo plaza-profesor
    ok = _assign_professors_grasp(problem, sol, rng, supervision_mu, alpha_rcl_supervision, normalize_supervision_dist=normalize_supervision_dist,
                                  supervision_context=supervision_context, deadline=deadline)

    # Validación completa
    if not ok or not sol.validate():
        raise ValueError("Failed to construct a feasible GRASP supervision assignment")
    return sol


# --------------------------------------------------
# Búsqueda local
# --------------------------------------------------

def _sample_neighbor_pairs(n_students, max_neighbors_per_pass, rng):
    """
    Genera una muestra aleatoria de parejas distintas de índices, utilizada para
    estudiantes en N1 y plazas ocupadas en N3, sin generar todas las combinaciones
    cuando se define un límite
    """
    total_pairs = n_students * (n_students - 1) // 2
    if total_pairs == 0:
        return []

    # Si no existe límite, explorar todas las parejas
    if max_neighbors_per_pass is None or max_neighbors_per_pass >= total_pairs:
        pairs = list(combinations(range(n_students), 2))
        rng.shuffle(pairs)
        return pairs

    # Seleccionar índices aleatorios de parejas sin reemplazo
    selected_indices = rng.sample(range(total_pairs), max_neighbors_per_pass)

    # Índice inicial de las parejas de cada estudiante
    row_starts = [i * (2 * n_students - i - 1) // 2 for i in range(n_students)]

    # Convertir los índices seleccionados en parejas (i, j)
    pairs = []
    for idx in selected_indices:
        i = bisect_right(row_starts, idx) - 1
        j = i + 1 + idx - row_starts[i]
        pairs.append((i, j))
    return pairs


def _first_improvement_n1(sol, tau_matrix, eta_matrix, tau_weight, eta_weight, rng, max_neighbors_per_pass, deadline):
                          # solución, matrices precalculadas, pesos, generador aleatorio, límite de vecinos y tiempo
    """
    Explora una muestra del vecindario N1 (será el swap de estudiantes) 
    mediante evaluación incremental de tau y eta. Aplica el primer movimiento 
    que mejora F_SP, devolviendo True si encuentra y aplica una mejora
    """
    n = sol.problem.n_students

    # Generación y exploración de vecinos
    for i1, i2 in _sample_neighbor_pairs(n, max_neighbors_per_pass, rng):
        if deadline is not None and time.monotonic() >= deadline:
            return False

        # Plazas actualmente asignadas
        j1 = sol.student_to_placement[i1]
        j2 = sol.student_to_placement[i2]
        
        delta_tau = float(tau_matrix[i1, j2] + tau_matrix[i2, j1] - tau_matrix[i1, j1] - tau_matrix[i2, j2]) # Variación incremental de tau
        delta_eta = float(eta_matrix[i1, j2] + eta_matrix[i2, j1] - eta_matrix[i1, j1] - eta_matrix[i2, j2]) # Variación incremental de eta
        delta = (tau_weight * delta_tau + eta_weight * delta_eta) / n # Variación de la función escalar estudiante-plaza

        # First improvement (maximización)
        if delta > 1e-12:
            if deadline is not None and time.monotonic() >= deadline:
                return False

            # Aplicar únicamente el movimiento aceptado
            if not _swap_student_placements(sol, i1, i2):
                raise RuntimeError("Invalid N1 movement")

            return True

    return False


def _omega_after_professor_move(loads, capacities, ratios, mean, variance, t_old, t_new):
                                # cargas, capacidades, proporciones, media, varianza y profesores afectados
    """
    Calcula el nuevo valor de omega tras reasignar una plaza de t_old a t_new, 
    sin modificar la solución. Utiliza la actualización incremental de la varianza
    cuando cambian dos proporciones de carga
    """
    n = len(ratios)

    # Variaciones de las proporciones de carga
    a = -1.0 / capacities[t_old]
    b = 1.0 / capacities[t_new]

    # Varianza hipotética tras realizar el movimiento
    new_variance = (variance + 2.0 * (a * (ratios[t_old] - mean) + b * (ratios[t_new] - mean)) / n + (a * a + b * b) / n - (a + b) ** 2 / n ** 2)

    # Recalcular casos casi nulos para evitar cancelación numérica
    if new_variance < 1e-12:
        new_ratios = ratios.copy()
        new_ratios[t_old] = ((loads[t_old] - 1) / capacities[t_old])
        new_ratios[t_new] = ((loads[t_new] + 1) / capacities[t_new])
        return float(np.std(new_ratios))

    # Nuevo valor de omega
    return float(np.sqrt(max(new_variance, 0.0)))


def _sample_professor_moves(sol, occupied, rng, max_neighbors_per_pass):
                            # solución, plazas ocupadas, generador aleatorio y límite de vecinos
    """
    Genera una muestra aleatoria sin reemplazo de movimientos
    plaza-profesor, considerando profesores con capacidad disponible
    """
    # Profesores que pueden recibir una plaza adicional
    available = [t for t in range(sol.problem.n_professors) if sol.professor_load[t] < sol.problem.prof_capacity[t]]

    # Número de combinaciones candidatas
    m = len(available)
    total = len(occupied) * m

    # Número máximo de combinaciones que se explorarán
    k = (total if max_neighbors_per_pass is None else min(total, max_neighbors_per_pass))

    # Muestreo de índices sin reemplazo
    for idx in rng.sample(range(total), k):
        i, t_idx = divmod(idx, m)
        j = occupied[i]
        t_new = available[t_idx]

        # Excluir el profesor que ya supervisa la plaza
        if sol.placement_to_professor[j] != t_new:
            yield j, t_new


def _first_improvement_n2(sol, occupied, placements_by_professor, lbar_by_professor, supervision_context, mu, rng, max_neighbors_per_pass, deadline):
                          # solución, plazas ocupadas, estructuras auxiliares, distancias, peso, generador aleatorio y límites
    """
    Explora el vecindario N2 (que será la reasignación de profesor) mediante evaluación incremental de dispersión y omega.
    Trabaja con first_improvement
    """
    p = sol.problem

    # Capacidades y cargas actuales
    capacities = np.asarray(p.prof_capacity, dtype=np.float64)
    loads = np.asarray(sol.professor_load, dtype=np.float64)

    # Proporciones, media, varianza y omega actuales
    ratios = loads / capacities
    mean = float(ratios.mean())
    variance = float(np.mean((ratios - mean) ** 2))
    omega = float(np.sqrt(variance))

    # Exploración de movimientos candidatos
    for j, t_new in _sample_professor_moves(sol, occupied, rng, max_neighbors_per_pass):
        if deadline is not None and time.monotonic() >= deadline:
            return False
        
        t_old = sol.placement_to_professor[j] # Profesor que actualmente supervisa la plaza

        # Nuevas listas hipotéticas de plazas supervisadas (no se modifica nada hasta que se aceptan)
        new_old = [q for q in placements_by_professor[t_old] if q != j] 
        new_new = sorted(placements_by_professor[t_new] + [j])

        # Nueva dispersión de los dos profesores afectados
        lbar_old = _lbar_for_professor(p, supervision_context, new_old) 
        lbar_new = _lbar_for_professor(p, supervision_context, new_new)
        delta_lbar = (lbar_old + lbar_new - lbar_by_professor[t_old] - lbar_by_professor[t_new]) # Variación de la dispersión global

        # Nuevo omega mediante cálculo incremental
        new_omega = _omega_after_professor_move(loads, capacities, ratios, mean, variance, t_old, t_new)

        # Variación de la función escalar de supervisión
        delta = (mu * delta_lbar / p.n_professors + (1.0 - mu) * (new_omega - omega))

        if deadline is not None and time.monotonic() >= deadline:
            return False

        # First improvement (minimización)
        if delta < -1e-12:

            # Aplicar el movimiento aceptado
            if not _move_placement_professor(sol, j, t_new):
                raise RuntimeError("Invalid N2 movement")

            # Actualizar las plazas supervisadas
            placements_by_professor[t_old] = new_old
            placements_by_professor[t_new] = new_new

            # Actualizar las dispersiones almacenadas
            lbar_by_professor[t_old] = lbar_old
            lbar_by_professor[t_new] = lbar_new

            return True

    return False


def _first_improvement_n3(sol, occupied, placements_by_professor, lbar_by_professor, supervision_context, mu, rng, max_neighbors_per_pass, deadline):
                          # solución, plazas ocupadas, estructuras auxiliares, distancias, peso, generador aleatorio y límites
    """
    Explora el vecindario N3 (que sería el swap de profesores) mediante evaluación incremental de la dispersión.
    Trabaja con first_improvement
    """
    # Si mu es cero, N3 no puede mejorar la función escalar
    if mu == 0.0:
        return False
    p = sol.problem

    # Explorar parejas de plazas ocupadas
    for i1, i2 in _sample_neighbor_pairs(len(occupied), max_neighbors_per_pass, rng):
        if deadline is not None and time.monotonic() >= deadline:
            return False

        # Plazas candidatas
        j1 = occupied[i1]
        j2 = occupied[i2]

        # Profesores que supervisan las plazas
        t1 = sol.placement_to_professor[j1]
        t2 = sol.placement_to_professor[j2]

        # Evitar intercambios sin efecto
        if t1 == t2:
            continue

        # Nuevas listas hipotéticas de plazas supervisadas (no se modifica nada hasta que se aceptan)
        new_1 = sorted(j2 if q == j1 else q for q in placements_by_professor[t1])
        new_2 = sorted(j1 if q == j2 else q for q in placements_by_professor[t2])

        # Nueva dispersión de los profesores afectados
        lbar_1 = _lbar_for_professor(p, supervision_context, new_1)
        lbar_2 = _lbar_for_professor(p, supervision_context, new_2)

        # Variación de la dispersión global
        delta_lbar = (lbar_1 + lbar_2 - lbar_by_professor[t1] - lbar_by_professor[t2])

        # Variación de f_pt (omega permanece constante)
        delta = mu * delta_lbar / p.n_professors

        if deadline is not None and time.monotonic() >= deadline:
            return False

        # First improvement (minimización)
        if delta < -1e-12:

            # Aplicar el movimiento aceptado
            if not _swap_placement_professors(sol, j1, j2):
                raise RuntimeError("Invalid N3 movement")

            # Actualizar las plazas supervisadas
            placements_by_professor[t1] = new_1
            placements_by_professor[t2] = new_2

            # Actualizar las dispersiones almacenadas
            lbar_by_professor[t1] = lbar_1
            lbar_by_professor[t2] = lbar_2

            return True

    return False


def local_search_first_improvement(initial_sol, weights, seed=None, normalize_student_dist=True, normalize_supervision_dist=True, deadline=None, max_neighbors_per_pass=1000, max_local_improvements=30,
                                   # solución inicial, pesos para la evaluación escalar, semilla, normalización de distancias, límite temporal absoluto, máximo de vecinos por pasada y máximo de mejoras aceptadas,
                                   tau_weight=0.5, eta_weight=0.5, supervision_mu=0.5, precomputed_components=None, supervision_context=None, on_state=None):
                                   # pesos de la fase constructiva, peso de dispersión, matrices precalculadas y distancias precalculadas, evaluar y registrar estados de la búsqueda
    """
    Búsqueda local GRASP mediante tres vecindarios independientes:
    - Intercambio de estudiantes (n1)
    - Reasignación de profesor (n2)
    - Intercambio de profesores (n3)

    Utiliza first improvement, evaluaciones incrementales y los pesos de la fase constructiva
    """
    # Validaciones iniciales
    if not (0 <= tau_weight <= 1 and 0 <= eta_weight <= 1 and abs(tau_weight + eta_weight - 1.0) <= 1e-12 and 0 <= supervision_mu <= 1):
        raise ValueError("Invalid local search weights")
    if max_neighbors_per_pass is not None and max_neighbors_per_pass < 0:
        raise ValueError("Invalid max_neighbors_per_pass")
    if max_local_improvements is not None and max_local_improvements < 0:
        raise ValueError("Invalid max_local_improvements")

    # Inicialización
    rng = random.Random(seed)
    current_sol = _copy_solution(initial_sol)
    p = current_sol.problem
    current_eval = evaluate_solution_scalar(current_sol, weights, normalize_student_dist=normalize_student_dist, normalize_supervision_dist=normalize_supervision_dist)

    # Si no es válida o se desactiva la búsqueda local
    if (not current_eval.get("valid", False) or max_local_improvements == 0 or max_neighbors_per_pass == 0):
        return current_sol, 0, current_eval
    if deadline is not None and time.monotonic() >= deadline:
        return current_sol, 0, current_eval

    # Ofrecer la solución constructiva al Pareto
    if on_state is not None:
        current_eval = on_state(current_sol, current_eval, 0, deadline)

    # Matrices de utilidades y distancias
    if precomputed_components is None:
        tau_matrix, eta_matrix, _ = _precompute_greedy_matrix(p, normalize_student_dist=normalize_student_dist) # tau y eta precalculadas
        del _
    else:
        tau_matrix, eta_matrix = precomputed_components

    if supervision_context is None:
        supervision_context = _build_supervision_cost_context(p, normalize_supervision_dist) # Reutilizar distancias de supervisión

    # Conjunto de plazas ocupadas (constante durante la búsqueda)
    occupied = [j for j in range(p.n_placements) if current_sol.placement_filled[j]]

    # Plazas supervisadas por cada profesor
    placements_by_professor = [[] for _ in range(p.n_professors)]
    for j in occupied:
        t = current_sol.placement_to_professor[j]
        placements_by_professor[t].append(j)

    # Reutilizar dispersiones de la evaluación inicial
    lbar_by_professor = list(current_eval["details"]["lbar_by_professor"])


    # Límites de mejoras 
    improvements = 0
    n1_limit = (None if max_local_improvements is None else (max_local_improvements + 1) // 2) # Parte de las mejoras para supervisión
    
    # Reservar parte del tiempo restante para supervisión
    n1_deadline = None
    if deadline is not None:
        now = time.monotonic()
        n1_deadline = now + 0.5 * max(0.0, deadline - now)
        n1_deadline = min(deadline, n1_deadline)

    # Búsqueda local estudiante-plaza (N1)
    while n1_limit is None or improvements < n1_limit:
        if n1_deadline is not None and time.monotonic() >= n1_deadline:
            break

        improved = _first_improvement_n1(current_sol, tau_matrix, eta_matrix, tau_weight, eta_weight, rng, max_neighbors_per_pass, n1_deadline)
        if not improved:
            break
        improvements += 1

        # Evaluar y ofrecer el nuevo estado al Pareto
        current_eval = (on_state(current_sol, None, improvements, n1_deadline) if on_state is not None else None)

    # Búsqueda local plaza-profesor (N2 y N3)
    neighborhood = 2
    consecutive_failures = 0

    while (consecutive_failures < 2 and (max_local_improvements is None or improvements < max_local_improvements)):
        if deadline is not None and time.monotonic() >= deadline:
            break

        # Seleccionar el vecindario correspondiente
        search = (_first_improvement_n2 if neighborhood == 2 else _first_improvement_n3)

        # Explorar el vecindario seleccionado
        improved = search(current_sol, occupied, placements_by_professor, lbar_by_professor, supervision_context, supervision_mu, rng, max_neighbors_per_pass, deadline)

        # Contadores
        if improved:
            improvements += 1
            consecutive_failures = 0

            # Evaluar y ofrecer el nuevo estado al Pareto
            current_eval = (on_state(current_sol, None, improvements, deadline) if on_state is not None else None)
        else:
            consecutive_failures += 1

        # Alternar entre N2 y N3
        neighborhood = 3 if neighborhood == 2 else 2

    # -------- Evaluación final --------

    # Si no se ha modificado la solución, reutilizar la evaluación inicial
    if improvements == 0:
        return current_sol, 0, current_eval

    # Comprobar la factibilidad de la solución resultante
    if not current_sol.validate():
        raise RuntimeError("Invalid solution after GRASP local search")

    # Evaluación final si todavía no se dispone de ella
    if current_eval is None:
        current_eval = evaluate_solution_scalar(current_sol, weights, normalize_student_dist=normalize_student_dist, normalize_supervision_dist=normalize_supervision_dist)
    return current_sol, improvements, current_eval


# --------------------------------------------------
# Ejecución principal GRASP
# --------------------------------------------------

def _sample_tau_eta_weights(rng):
    """
    Genera pesos aleatorios para combinar tau y eta en el constructivo GRASP.
    """
    tau_weight = rng.random()
    eta_weight = 1.0 - tau_weight

    return tau_weight, eta_weight # pesos finales


def _guided_deadline(phase_deadline, constructive_time_limit_seconds, use_random_fallback, fallback_time_fraction):
                     # límite temporal absoluto de la fase, límite adicional del constructivo, booleano de fallback y fracción de tiempo reservada para fallback 
    """
    Calcula la deadline del constructivo guiado, reservando tiempo para su fallback si está activado
    """
    now = time.monotonic()

    # Reserva temporal para el fallback
    reserve = (fallback_time_fraction * max(0.0, phase_deadline - now) if use_random_fallback else 0.0)

    # Deadline del constructivo guiado
    guided_deadline = phase_deadline - reserve

    # Aplicar el límite constructivo adicional
    if constructive_time_limit_seconds is not None:
        guided_deadline = min(guided_deadline, now + constructive_time_limit_seconds)

    return guided_deadline


def run_grasp(
    problem,                              # Instancia del problema
    weights,                              # Pesos para la evaluación escalar auxiliar
    alpha_rcl = 0.3,                      # Parámetro de la RCL
    time_limit_seconds = 60,              # Límite de tiempo
    max_iterations = None,                # Máximo de iteraciones
    max_pareto_size = None,               # Tamaño máximo opcional del Pareto
    base_seed = None,                     # Semilla base para reproducibilidad (cada iteración suma su número a esta semilla)
    normalize_student_dist = True,        # booleano para normalizar distancias estudiante-empresa
    normalize_supervision_dist = True,    # booleano para normalizar distancias de supervisión centro-empresa y empresa-empresa
    constructive_max_attempts = 5,        # Máximo de intentos del constructivo
    constructive_time_limit_seconds = 20, # Límite máximo adicional por constructivo guiado
    use_random_fallback = True,           # Activar los fallbacks aleatorios independientes de ambas capas
    random_fallback_max_attempts = 50,    # Máximo de intentos del fallback estudiante-plaza
    local_max_neighbors_per_pass = 1000,  # Máximo de candidatos explorados por pasada de cada vecindario
    local_max_improvements = 30,          # Máximo global de mejoras aceptadas durante la búsqueda local
    verbose = True,                       # booleano para imprimir estadísticas durante la ejecución
    randomize_constructive_weights=True,  # booleano para randomizar los pesos de la fase constructiva
    alpha_rcl_supervision=0.3,            # Parámetro RCL plaza-profesor
    fixed_supervision_mu=None,            # Peso fijo de dispersión (None = aleatorio)
    iteration_time_limit_seconds=30.0,    # Límite temporal por iteración
    fallback_time_fraction=0.20,          # Fracción reservada para fallback por capa
    finalization_time_fraction=0.05,      # Fracción reservada para evaluación final y Pareto
    pareto_registration_mode="accepted"   # Política de registro en Pareto
):
    """
    Ejecuta repetidamente el esquema GRASP completo (constructivo + búsqueda local + registro en Pareto)
    hasta que se cumple el criterio de parada, acumulando además estadísticas de la ejecución
    """
    # Validaciones iniciales
    if not np.isfinite(time_limit_seconds) or time_limit_seconds <= 0:
        raise ValueError("time_limit_seconds must be finite and > 0")
    if not (0.0 <= alpha_rcl <= 1.0):
        raise ValueError(f"alpha_rcl must be in [0,1], got {alpha_rcl}") # Validar rango de alpha_rcl
    if not 0.0 <= alpha_rcl_supervision <= 1.0:
        raise ValueError("Invalid supervision RCL") # Validar parámetro RCL de supervisión
    if fixed_supervision_mu is not None and not 0.0 <= fixed_supervision_mu <= 1.0:
        raise ValueError("Invalid fixed mu") # Validar peso fijo de supervisión, si se ha definido
    if iteration_time_limit_seconds is not None and (not np.isfinite(iteration_time_limit_seconds) or iteration_time_limit_seconds <= 0):
        raise ValueError("Invalid iteration_time_limit_seconds")
    if constructive_time_limit_seconds is not None and (not np.isfinite(constructive_time_limit_seconds) or constructive_time_limit_seconds < 0):
        raise ValueError("Invalid constructive_time_limit_seconds")
    if not 0.0 <= fallback_time_fraction < 1.0:
        raise ValueError("Invalid fallback_time_fraction")
    if not 0.0 < finalization_time_fraction < 1.0:
        raise ValueError("Invalid finalization_time_fraction")
    if pareto_registration_mode not in ("final", "constructive_final", "accepted"):
        raise ValueError("Invalid pareto_registration_mode") # Validar la política de registro en Pareto
    
    weights.validate() # Pesos válidos para evaluación escalar

    # Inicialización global del tiempo, contadores y Pareto
    start = time.monotonic()
    deadline = start + time_limit_seconds

    iteration = 0
    generated = 0
    feasible = 0
    failures = 0
    inserted = 0
    local_improvements_total = 0
    pareto_set = []
    pareto_candidates_by_source = {"constructive": 0, "accepted": 0, "final": 0}
    pareto_registration_seconds = 0.0

    # Contadores para los fallback
    fallback_used = 0
    fallback_student_attempts = 0
    fallback_student_used = 0
    fallback_supervision_attempts = 0
    fallback_supervision_used = 0

    # Precalcular las matrices tau, eta y distancias de supervisión una sola vez por ejecución
    tau_matrix, eta_matrix, _ = _precompute_greedy_matrix(problem, normalize_student_dist=normalize_student_dist) 
    precomputed_components = (tau_matrix, eta_matrix)
    del _ # Eliminar la matriz greedy inicial para calcularla con los pesos correspondientes por iteración
    supervision_context = _build_supervision_cost_context(problem, normalize_supervision_dist)

    # Bucle principal del GRASP (construir, mejorar, registrar)
    while True:
        # Criterios de parada
        now = time.monotonic()
        if now >= deadline: # Tiempo
            break
        if max_iterations is not None and iteration >= max_iterations: # Iteraciones
            break

        # Presupuesto temporal de la iteración
        iteration_deadline = deadline

        if iteration_time_limit_seconds is not None:
            iteration_deadline = min(deadline, now + iteration_time_limit_seconds)

        # Presupuesto disponible, reservando tiempo para finalizar
        work_budget = (iteration_deadline - now) * (1.0 - finalization_time_fraction)

        # Deadlines acumulativas de las distintas fases
        student_phase_deadline = now + 0.40 * work_budget
        supervision_phase_deadline = now + 0.80 * work_budget
        local_search_deadline = now + work_budget
        
        # Semilla e iteración
        seed = None if base_seed is None else base_seed + iteration
        iteration += 1
        generated += 1
        
        # Generación de pesos aleatorios para la fase constructiva
        iter_rng = random.Random(seed)

        if randomize_constructive_weights:
            tau_weight, eta_weight = _sample_tau_eta_weights(iter_rng)
        else:
            tau_weight, eta_weight = 0.5, 0.5

        # Generación del peso de supervisión de esta iteración
        supervision_mu = (iter_rng.random() if fixed_supervision_mu is None else fixed_supervision_mu)

        try:
            # Inicialización
            student_rng = random.Random(seed)
            student_fallback, supervision_fallback = False, False

            # -------- Constructivo GRASP estudiante-plaza --------
            student_deadline = _guided_deadline(student_phase_deadline, constructive_time_limit_seconds, use_random_fallback, fallback_time_fraction)

            try:
                # Constructivo guiado estudiante-plaza
                constructed_sol = _construct_grasp_students(problem, student_rng, alpha_rcl=alpha_rcl, normalize_student_dist=normalize_student_dist, max_attempts=constructive_max_attempts,
                                                            deadline=student_deadline, tau_weight=tau_weight, eta_weight=eta_weight, precomputed_components=precomputed_components)
            except (TimeoutError, ValueError) as e:
                constructed_sol = None
                if verbose:
                    print(f"[GRASP student constructive failure] "
                          f"iteration={iteration}, seed={seed}, error={repr(e)}")

            if time.monotonic() >= deadline:
                break

            # -------- Fallback estudiante-plaza --------
            if (constructed_sol is None and use_random_fallback and time.monotonic() < student_phase_deadline):
                fallback_student_attempts += 1
                fallback_seed = (None if seed is None else seed + 2000000)

                try:
                    # Generar exclusivamente la asignación estudiante-plaza
                    constructed_sol = generate_random_student_feasible_fixing(problem, seed=fallback_seed, max_attempts=random_fallback_max_attempts, deadline=student_phase_deadline)
                    fallback_student_used += 1
                    student_fallback = True
                    if verbose:
                        print(f"[GRASP student fallback used] "
                              f"iteration={iteration}, seed={fallback_seed}")

                except (TimeoutError, ValueError) as e:
                    constructed_sol = None
                    if verbose:
                        print(f"[GRASP student fallback failure] "
                              f"iteration={iteration}, error={repr(e)}")

            # Comprobar el tiempo global
            if time.monotonic() >= deadline:
                break

            # Si no existe asignación estudiante-plaza factible, no se puede continuar con la supervisión
            if constructed_sol is None:
                failures += 1
                continue

            # -------- Constructivo GRASP plaza-profesor --------

            if time.monotonic() >= supervision_phase_deadline:
                failures += 1
                continue

            # Deadline del constructivo guiado de supervisión
            supervision_deadline = _guided_deadline(supervision_phase_deadline, constructive_time_limit_seconds, use_random_fallback, fallback_time_fraction)

            try:
                # Constructivo guiado de supervisión sobre las plazas obtenidas mediante el constructivo o fallback anterior
                ok = _assign_professors_grasp(problem, constructed_sol, student_rng, supervision_mu, alpha_rcl_supervision, normalize_supervision_dist=normalize_supervision_dist, 
                                              supervision_context=supervision_context, deadline=supervision_deadline)

            except TimeoutError:
                ok = False
                if verbose:
                    print(f"[GRASP supervision constructive timeout] "
                         f"iteration={iteration}, seed={seed}")

            if time.monotonic() >= deadline:
                break

            # -------- Fallback plaza-profesor --------

            if (not ok and use_random_fallback and time.monotonic() < supervision_phase_deadline):
                fallback_supervision_attempts += 1
                fallback_seed = (None if seed is None else seed + 3000000)
                fallback_rng = random.Random(fallback_seed)

                # Eliminar la asignación de profesores
                _reset_professor_assignment(constructed_sol)

                # Asignar profesores aleatoriamente sin modificar las asignaciones estudiante-plaza
                try:
                    ok = _assign_professors_with_repair(problem, constructed_sol, fallback_rng, deadline=supervision_phase_deadline)
                except TimeoutError:
                    ok = False

                if ok and constructed_sol.validate():
                    fallback_supervision_used += 1
                    supervision_fallback = True

                    if verbose:
                        print(f"[GRASP supervision fallback used] "
                              f"iteration={iteration}, seed={fallback_seed}")

                elif verbose:
                    print(f"[GRASP supervision fallback failure] "
                          f"iteration={iteration}, seed={fallback_seed}")

            if time.monotonic() >= deadline:
                break

            # Comprobar la factibilidad de la solución completa
            if not ok or not constructed_sol.validate():
                failures += 1
                continue

            # Contabilizar construcciones completas con algún fallback
            if student_fallback or supervision_fallback:
                fallback_used += 1

            # -------- Búsqueda local --------

            # Último estado registrado en esta iteración
            last_registered_step = -1
            def register_state(sol, evaluation, step, stage_deadline, final=False):
                """
                Evalúa y ofrece un estado al Pareto externo, según la política de registro seleccionada.
                """
                nonlocal pareto_set, inserted, last_registered_step
                nonlocal pareto_registration_seconds
                
                if step == last_registered_step: # Evitar registrar dos veces el mismo estado
                    return evaluation
                
                if not final: # Control de registros opcionales
                    if pareto_registration_mode == "final":
                        return evaluation
                    if (step > 0 and pareto_registration_mode != "accepted"):
                        return evaluation
                    if (stage_deadline is not None and time.monotonic() >= stage_deadline):
                        return evaluation

                # Medir el coste del registro
                registration_start = time.monotonic()
                try:
                    # Evaluar si no se dispone de una evaluación completa
                    if evaluation is None:
                        evaluation = evaluate_solution_scalar(sol, weights, normalize_student_dist=normalize_student_dist, normalize_supervision_dist=normalize_supervision_dist)
                    if not evaluation.get("valid", False):
                        raise RuntimeError("Invalid GRASP Pareto candidate")

                    # Copiar los estados que todavía pueden modificarse
                    candidate = sol if final else _copy_solution(sol)

                    # No iniciar un registro opcional fuera de plazo
                    if (not final and stage_deadline is not None and time.monotonic() >= stage_deadline):
                        return evaluation

                    # Registro mediante el mecanismo común
                    reg = register_solution_in_pareto(
                        sol=candidate,
                        pareto_set=pareto_set,
                        iteration=iteration,
                        seed=seed,
                        weights=weights,
                        max_pareto_size=max_pareto_size,
                        normalize_student_dist=normalize_student_dist,
                        normalize_supervision_dist=normalize_supervision_dist,
                        precomputed_multi_eval=evaluation,
                        precomputed_scalar_eval=evaluation
                    )

                    if not reg["valid"]:
                        raise RuntimeError("Invalid GRASP Pareto registration")

                    # Actualizar Pareto y último estado procesado
                    pareto_set = reg["pareto_set"]
                    last_registered_step = step

                    # Identificar el origen del registro
                    source = ("final" if final else ("constructive" if step == 0 else "accepted"))
                    pareto_candidates_by_source[source] += 1

                    # Contabilizar las inserciones efectivas
                    if reg["was_inserted"]:
                        inserted += 1
                    return evaluation

                finally:
                    pareto_registration_seconds += (time.monotonic() - registration_start)

            # Semilla independiente para búsqueda local
            ls_seed = None if seed is None else seed + 1000000

            # Aplicar búsqueda local con límites de vecinos evaluados y control temporal
            improved_sol, n_improvements, improved_eval = local_search_first_improvement(initial_sol=constructed_sol, weights=weights, seed=ls_seed, normalize_student_dist=normalize_student_dist, 
                                                                                         normalize_supervision_dist=normalize_supervision_dist, deadline=local_search_deadline, max_neighbors_per_pass=local_max_neighbors_per_pass,
                                                                                         max_local_improvements=local_max_improvements, tau_weight=tau_weight, eta_weight=eta_weight, supervision_mu=supervision_mu, 
                                                                                         precomputed_components=precomputed_components, supervision_context=supervision_context, 
                                                                                         on_state=(register_state if pareto_registration_mode != "final" else None))

            # Comprobar la validez de la evaluación
            if not improved_eval.get("valid", False):
                failures += 1
                continue

            # -------- Registro en Pareto externo --------

            # Garantizar el registro de la solución final
            register_state(improved_sol, improved_eval, n_improvements, stage_deadline=None, final=True)

            # Contabilizar la iteración completada
            feasible += 1
            local_improvements_total += n_improvements

            if time.monotonic() >= deadline:
                break

        except TimeoutError:
            if time.monotonic() >= deadline:
                break
            failures += 1
            continue

        # Salida de progreso
        if verbose and iteration % 10 == 0:
            print(
                f"[it={iteration}] "
                f"generated={generated} feasible={feasible} failures={failures} "
                f"pareto_size={len(pareto_set)} "
                f"local_improvements={local_improvements_total} "
                f"fallback_used={fallback_used} "
                f"fallback_student_attempts={fallback_student_attempts} "
                f"fallback_student_used={fallback_student_used} "
                f"fallback_supervision_attempts={fallback_supervision_attempts} "
                f"fallback_supervision_used={fallback_supervision_used}"
            )

    total_time = time.monotonic() - start

    return {"pareto_set": pareto_set,
            "stats": {
                "iterations": iteration,
                "generated": generated,
                "feasible": feasible,
                "failures": failures,
                "inserted_into_pareto": inserted,
                "pareto_registration_mode": pareto_registration_mode,
                "pareto_candidates": sum(pareto_candidates_by_source.values()),
                "pareto_constructive_candidates": pareto_candidates_by_source["constructive"],
                "pareto_accepted_candidates": pareto_candidates_by_source["accepted"],
                "pareto_final_candidates": pareto_candidates_by_source["final"],
                "pareto_registration_seconds": pareto_registration_seconds,
                "fallback_used": fallback_used,
                "fallback_student_attempts": fallback_student_attempts,
                "fallback_student_used": fallback_student_used,
                "fallback_supervision_attempts": fallback_supervision_attempts,
                "fallback_supervision_used": fallback_supervision_used,
                "pareto_size": len(pareto_set),
                "elapsed_seconds": total_time,
                "deadline_overrun_seconds": max(0.0, total_time - time_limit_seconds),
                "alpha_rcl": alpha_rcl,
                "local_improvements_total": local_improvements_total,
                "constructive_max_attempts": constructive_max_attempts,
                "iteration_time_limit_seconds": iteration_time_limit_seconds,
                "fallback_time_fraction": fallback_time_fraction,
                "finalization_time_fraction": finalization_time_fraction,
                "constructive_time_limit_seconds": constructive_time_limit_seconds,
                "local_max_neighbors_per_pass": local_max_neighbors_per_pass,
                "local_max_improvements": local_max_improvements,
                "use_random_fallback": use_random_fallback,
                "random_fallback_max_attempts": random_fallback_max_attempts,
                "randomize_constructive_weights": randomize_constructive_weights,
                "alpha_rcl_supervision": alpha_rcl_supervision,
                "fixed_supervision_mu": fixed_supervision_mu,
            }
        } # Diccionario con el conjunto Pareto final, estadísticas de ejecución y parámetros usados