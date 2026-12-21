# Algoritmo genético multiobjetivo (NSGA-III) que genera y evoluciona soluciones factibles del problema, aplicando
# cruce, mutación y repair, y evaluándolas según los objetivos del modelo

# ----------------------------
# Imports
# ----------------------------
import copy
import numpy as np
import random
import math
import time
from deap import base, creator, tools
from numbers import Integral

from metaheuristics.scripts.random_feasible_fixing import generate_random_feasible_fixing, _preprocess, RandomFeasibilityError
from tools.evaluator import evaluate_solution_multi
from tools.multiobjective_search import register_solution_in_pareto
from tools.solution import Solution


# ----------------------------
# Configuración DEAP
# ----------------------------

def _ensure_deap_types():
    """
    DEAP necesita que se le especifique cómo es una solución (individuo) 
    y cómo se mide su calidad (fitness). Esta función comprueba si estos 
    tipos ya existen y los crea en caso contrario
    """
    # Creación del tipo de fitness multiobjetivo
    if not hasattr(creator, "FitnessSIPAMulti"):
        creator.create(
            "FitnessSIPAMulti",               # nombre del tipo de fitness
            base.Fitness,                     # clase base de DEAP que gestiona la evaluación
            weights=(1.0, 1.0, -1.0, -1.0)    # max tau, max eta, min lbar, min omega
        )

    # Creación del tipo de individuo --> lista con el fitness definido arriba
    if not hasattr(creator, "IndividualSIPA"):
        creator.create(
            "IndividualSIPA",                 # nombre del nuevo tipo de individuo       
            list,                             # estructura del individuo (lista de genes)
            fitness=creator.FitnessSIPAMulti  # tipo de fitness asociado a cada individuo
        )


# -----------------------------------------------------------------
# Utilidades de conversión y reconstrucción Solution ↔ Individuo
# -----------------------------------------------------------------

def _invalidate_individual_evaluation(individual): # objeto IndividualSIPA
    """
    Invalida la evaluación cuando cambia el cromosoma o el contexto de evaluación
    """
    individual.cached_multi_eval = None
    individual.cached_eval_context = None

    if individual.fitness.valid:
        del individual.fitness.values


def _update_individual_from_solution(individual, sol): # objeto IndividualSIPA, objeto Solution
    """
    Actualiza las dos capas del cromosoma y su Solution cacheada a partir de una solución completa factible.
    Invalida la evaluación únicamente si cambia la solución
    """
    student_genes = list(sol.student_to_placement)
    professor_genes = list(sol.placement_to_professor)

    # Recuperar la solución anterior
    previous_sol = getattr(individual, "cached_solution", None)

    # Comprobar si han cambiado las asignaciones
    unchanged = (
        previous_sol is not None
        and previous_sol.problem is sol.problem
        and previous_sol.student_to_placement == student_genes
        and previous_sol.placement_to_professor == professor_genes
    )

    # Copia independiente de la solución
    cached_solution = _copy_solution(sol)

    # Actualizar el cromosoma (las dos capas) y su solución cacheada
    individual[:] = [student_genes, professor_genes]
    individual.cached_solution = cached_solution

    # Invalidar la evaluación solo si existe un cambio real
    if not unchanged:
        _invalidate_individual_evaluation(individual)


def solution_to_individual(sol): # Objeto Solution
    """
    Convierte una Solution factible en un individuo DEAP (individuo genético)
    formado por las dos capas de asignación
    """
    ind = creator.IndividualSIPA()
    _update_individual_from_solution(ind, sol)
    return ind # individuo DEAP del tipo IndividualSIPA


def _copy_solution(sol): # objeto Solution
    """
    Crea una copia manual de la solución para poder modificarla sin alterar la original
    """
    # Nueva solución vacía
    new_sol = Solution(sol.problem)

    # Copia una a una las estructuras internas relevantes de la solución
    new_sol.student_to_placement = list(sol.student_to_placement)
    new_sol.placement_to_professor = list(sol.placement_to_professor)
    new_sol.company_load = list(sol.company_load)
    new_sol.professor_load = list(sol.professor_load)
    new_sol.placement_filled = list(sol.placement_filled)

    return new_sol # otra solución con el mismo contenido, pero independiente


def individual_to_solution(problem, individual):
                           # instancia del problema, cromosoma/individuo a reconstruir
    """
    Reconstruye de forma determinista una Solution completa a partir de las dos capas del cromosoma.
    Devuelve None si las asignaciones no son factibles. No realiza repair ni introduce aleatoriedad
    """

    # Comprobar la estructura del cromosoma
    if len(individual) != 2:
        return None

    assignments, professors = individual

    # Comprobar dimensiones
    if len(assignments) != problem.n_students:
        return None
    if len(professors) != problem.n_placements:
        return None

    # Admitir enteros de Python y NumPy, no booleanos
    def is_integer(value):
        return isinstance(value, Integral) and not isinstance(value, bool)

    # Validar índices de plazas
    if any(not is_integer(j) or not 0 <= j < problem.n_placements for j in assignments):
        return None

    # Validar índices de profesores
    if any(not is_integer(t) or not -1 <= t < problem.n_professors for t in professors):
        return None

    # Crear solución vacía
    sol = Solution(problem)

    # Reconstruir ambas asignaciones
    for i, j in enumerate(assignments):
        t = professors[j]

        # Una plaza ocupada debe tener profesor
        if t == -1:
            return None

        try:
            sol.assign(i, int(j), int(t))
        except ValueError:
            return None

    # Las plazas libres no deben tener profesor
    for j, t in enumerate(professors):
        if not sol.placement_filled[j] and t != -1:
            return None

    # Validación completa de las restricciones
    if not sol.validate():
        return None

    return sol


# ---------------------------------------------------------------
# Utilidades de repair del cromosoma
# ---------------------------------------------------------------

def _count_stat(stats, key, amount=1):
    """
    Incrementa el contador de una estadística.
    """
    if stats is not None:
        stats[key] = stats.get(key, 0) + amount


def _repair_professor_assignments(problem, occupied_placements, proposed_professors, rng, parent1=None, parent2=None, deadline=None):
                                 # instancia del problema, plazas ocupadas, profesores propuestos para cada plaza,
                                 # generador aleatorio, vectores plaza -> profesor de los padres, límite de tiempo
    """
    Repara la capa plaza -> profesor respetando las capacidades de los profesores
    y conservando la mayor cantidad posible de información genética heredada
    """
    # Comprobar el límite de tiempo
    def check_deadline():
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("NSGA-III: deadline alcanzada")

    # Comprobar que un índice sea entero y esté dentro del rango permitido
    def valid_index(value, upper):
        return isinstance(value, Integral) and not isinstance(value, bool) and 0 <= value < upper

    check_deadline()

    # Inicialización de variables
    n_placements = problem.n_placements
    n_professors = problem.n_professors
    prof_capacity = problem.prof_capacity

    # Copia de las plazas ocupadas y recuperación de los vectores docentes de los padres disponibles
    occupied = list(occupied_placements)
    parents = [p for p in (parent1, parent2) if p is not None]

    # Validaciones de entrada y capacidad global
    if (len(occupied) != problem.n_students
            or any(not valid_index(j, n_placements) for j in occupied)
            or len(set(occupied)) != len(occupied)
            or len(proposed_professors) != n_placements
            or any(len(p) != n_placements for p in parents)
            or sum(prof_capacity) < len(occupied)):
        return None

    # Ordenar las plazas para garantizar la reproducibilidad
    occupied.sort()

    # Inicializar las estructuras auxiliares del repair
    placement_to_professor = [-1] * n_placements
    placements_by_professor = [[] for _ in range(n_professors)]
    pending_placements = []

    # Recorrer únicamente las plazas ocupadas
    for j in occupied:
        check_deadline()

        # Profesor propuesto para la plaza j
        t = proposed_professors[j]

        # Conservar la asignación si el profesor es válido
        if valid_index(t, n_professors):
            placement_to_professor[j] = int(t)
            placements_by_professor[t].append(j)
        else:
            # La plaza queda pendiente de asignar profesor
            pending_placements.append(j)

    # Calcular la carga real de cada profesor
    professor_load = [len(group) for group in placements_by_professor]
    for t, group in enumerate(placements_by_professor):
        check_deadline()

        # Número de plazas que exceden la capacidad del profesor
        excess = professor_load[t] - prof_capacity[t]

        # Si el profesor no está sobrecargado, conservar sus asignaciones
        if excess <= 0:
            continue

        # Mezclar las plazas para desempatar aleatoriamente
        rng.shuffle(group)

        # Priorizar la liberación de plazas en las que no coinciden ambos padres
        group.sort(key=lambda j: len(parents) == 2 and all(valid_index(p[j], n_professors) and p[j] == t for p in parents))

        # Liberar únicamente las plazas que exceden la capacidad
        for j in group[:excess]:
            check_deadline()

            placement_to_professor[j] = -1
            professor_load[t] -= 1
            pending_placements.append(j)

    # --- Completar pendientes utilizando información parental
    # Mezclar las plazas pendientes para evitar favorecer siempre a las mismas
    rng.shuffle(pending_placements)
    unresolved_placements = []
    for j in pending_placements:
        check_deadline()

        # Obtener profesores heredados válidos y con capacidad disponible
        candidates = sorted({
            int(p[j]) for p in parents
            if valid_index(p[j], n_professors)
            and professor_load[p[j]] < prof_capacity[p[j]]
        })

        # Si existe alguna alternativa parental factible, elegir una aleatoriamente
        if candidates:
            t = rng.choice(candidates)
            placement_to_professor[j] = t
            professor_load[t] += 1
        else:
            # No existe ninguna alternativa parental factible
            unresolved_placements.append(j)

    # --- Completar las plazas restantes de forma aleatoria
    # Obtener los profesores que todavía tienen capacidad disponible
    available_professors = [t for t in range(n_professors) if professor_load[t] < prof_capacity[t]]
    for j in unresolved_placements:
        check_deadline()

        # Si no quedan profesores disponibles, el repair ha fallado
        if not available_professors:
            return None

        # Elegir aleatoriamente un profesor con capacidad disponible
        t = rng.choice(available_professors)

        # Asignar la plaza y actualizar la carga del profesor
        placement_to_professor[j] = t
        professor_load[t] += 1

        # Si el profesor alcanza su capacidad máxima, deja de estar disponible
        if professor_load[t] == prof_capacity[t]:
            available_professors.remove(t)

    check_deadline()

    return placement_to_professor  # Vector plaza -> profesor reparado


def _dependency_placement_set(problem): # instancia del problema
    """
    Construye el conjunto de plazas que están afectadas por alguna dependencia
    """
    dep_set = set()
    
    # Recorre todos los bloques de dependencias y añade sus plazas al conjunto
    for block in problem.dependencies:
        for j in block:
            dep_set.add(j)
    return dep_set # set con todas las plazas que participan en dependencias


def _placement_owner(assignments): # lista de longitud n_students con la plaza j asignada a cada estudiante i (assignments[i] = j)
    """
    Invierte la representación student -> placement para poder saber rápidamente qué estudiante ocupa una plaza concreta
    """
    return {j: i for i, j in enumerate(assignments)} # diccionario placement -> student


def _valid_placement_index(value, n_placements):
                          # valor a comprobar, número total de plazas
    """
    Comprueba que una plaza sea un índice entero válido
    """
    return isinstance(value, Integral) and not isinstance(value, bool) and 0 <= value < n_placements


def _validate_student_assignments(problem, assignments):
                                 # instancia del problema, lista de con la plaza j asignada al estudiante i (assignments[i] = j)
    """
    Valida exclusivamente la capa estudiante -> plaza
    """

    # Comprobar que todos los estudiantes tienen plaza
    if len(assignments) != problem.n_students:
        return False

    # Comprobar que los índices de plazas son válidos
    if any(not _valid_placement_index(j, problem.n_placements) for j in assignments):
        return False

    # Comprobar que no existen plazas duplicadas
    occupied = set(assignments)
    if len(occupied) != problem.n_students:
        return False

    # Calcular las cargas de las empresas
    company_load = [0] * problem.n_companies
    for j in occupied:
        company_load[problem.placement_company[j]] += 1

    # Comprobar cuotas mínimas y máximas
    for k in range(problem.n_companies):
        if not problem.company_min[k] <= company_load[k] <= problem.company_max[k]:
            return False

    # Comprobar que los bloques de dependencias están
    # completamente ocupados o completamente libres
    for block in problem.dependencies:
        filled = sum(j in occupied for j in block)
        if filled != 0 and filled != len(block):
            return False
    return True


def _student_blocks_by_company(problem):
                              # instancia del problema
    """
    Adapta el preprocesado de Random para tratar todas las
    plazas como bloques agrupados por empresa
    """
    # Comprobar las hipótesis sobre los bloques de dependencias
    dependent_placements = set()
    for block in problem.dependencies:
        if not block:
            continue

        # Comprobar índices válidos
        if any(not _valid_placement_index(j, problem.n_placements) for j in block):
            return None

        # Empresa a la que pertenece el bloque
        k = problem.placement_company[block[0]]

        # Comprobar que los bloques no se solapan y que todas sus plazas pertenecen a la misma empresa
        if (len(set(block)) != len(block)
                or any(j in dependent_placements
                       or problem.placement_company[j] != k
                       for j in block)):
            return None

        dependent_placements.update(block)

    # Reutilizar el preprocesado existente de Random
    pre = _preprocess(problem)
    blocks_by_company = []
    for k in range(problem.n_companies):

        # Recuperar los bloques de dependencias de la empresa
        blocks = [list(block) for block in pre.dep_blocks_by_company[k]]

        # Añadir las plazas independientes como bloques de tamaño 1
        blocks.extend([j] for j in pre.nondep_by_company[k])
        blocks_by_company.append(blocks)

    return blocks_by_company


def _select_student_placements(problem, desired, parents, rng, deadline=None, max_transitions=250000):
                              # instancia del problema, lista con las plazas que el cromosoma propone asignar a cada estudiante,
                              # lista de padres (cada uno es una lista de plazas), generador aleatorio, límite de tiempo, máximo de transiciones
    """
    Selecciona exactamente n_students plazas respetando las cuotas
    de empresa y los bloques de dependencias. Prioriza conservar las plazas propuestas
    por el descendiente y, en caso de empate, las plazas heredadas de los padres
    """
    def check_deadline():
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("NSGA-III: deadline alcanzada")

    check_deadline()

    # Agrupar las plazas en bloques por empresa para poder tratarlas como unidades indivisibles
    blocks_by_company = _student_blocks_by_company(problem)
    if blocks_by_company is None:
        return None

    # Recuperar las plazas propuestas por el descendiente y por los padres
    desired_placements = {j for j in desired if j != -1}
    parental_placements = {int(j) for parent in parents for j in parent if _valid_placement_index(j, problem.n_placements)}
    n_students = problem.n_students
    transitions = 0

    # Calcular las cantidades factibles de plazas por empresa
    company_options = []
    for k, blocks in enumerate(blocks_by_company):
        check_deadline()

        max_count = min(int(problem.company_max[k]), n_students)

        # Número de plazas --> (puntuación genética, plazas seleccionadas)
        states = {0: ((0, 0), ())}
        for block in blocks:
            check_deadline()

            # Calcular la información genética conservada por el bloque
            block_score = (sum(j in desired_placements for j in block),
                           sum(j in parental_placements for j in block))

            # Conservar la posibilidad de no activar el bloque
            updated = states.copy()
            for count, (score, selected) in states.items():
                check_deadline()

                transitions += 1
                if transitions > max_transitions:
                    return None

                new_count = count + len(block)

                # No superar la capacidad máxima de la empresa
                if new_count > max_count:
                    continue

                new_score = (score[0] + block_score[0], score[1] + block_score[1])
                current = updated.get(new_count)

                # Conservar la combinación con mayor información genética
                if (current is None or new_score > current[0] or (new_score == current[0] and rng.randrange(2) == 0)):
                    updated[new_count] = (new_score, selected + tuple(block))

            states = updated

        # Descartar cantidades inferiores a la cuota mínima
        options = {count: entry for count, entry in states.items() if count >= problem.company_min[k]}
        if not options:
            return None

        company_options.append(options)

    # Calcular las cantidades alcanzables por las empresas restantes
    reachable = [0] * (problem.n_companies + 1) # Cada bit representa una cantidad de plazas alcanzable
    reachable[-1] = 1  # Sin empresas restantes solo pueden seleccionarse 0 plazas
    mask = (1 << (n_students + 1)) - 1
    for k in range(problem.n_companies - 1, -1, -1):
        check_deadline()

        for count in company_options[k]:
            check_deadline()
            reachable[k] |= reachable[k + 1] << count
        reachable[k] &= mask

    # Comprobar si pueden seleccionarse exactamente n_students plazas
    if ((reachable[0] >> n_students) & 1) == 0:
        return None

    # Combinar las opciones factibles de las empresas
    scores = {0: (0, 0)}
    history = []
    for k, options in enumerate(company_options):
        check_deadline()

        new_scores = {}
        choices = {}
        for total, score in scores.items():
            for count, (local_score, _) in options.items():
                check_deadline()

                transitions += 1
                if transitions > max_transitions:
                    return None

                new_total = total + count
                remaining = n_students - new_total

                # Comprobar anticipadamente que las empresas restantes pueden completar exactamente las plazas que faltan
                if remaining < 0 or ((reachable[k + 1] >> remaining) & 1) == 0:
                    continue

                new_score = (score[0] + local_score[0], score[1] + local_score[1])
                current = new_scores.get(new_total)

                if (current is None or new_score > current or (new_score == current and rng.randrange(2) == 0)):
                    new_scores[new_total] = new_score
                    choices[new_total] = (total, count)

        scores = new_scores
        history.append(choices)

    if n_students not in scores:
        return None

    # Recuperar las plazas seleccionadas
    occupied = set()
    total = n_students
    for k in range(problem.n_companies - 1, -1, -1):
        check_deadline()

        previous_total, count = history[k][total]
        occupied.update(company_options[k][count][1])
        total = previous_total

    check_deadline()
    return occupied


def _try_align_student_assignments_with_template(problem, desired, template_assignments, rng, deadline=None):
                                                # instancia del problema, lista con las plazas que el cromosoma propone asignar a cada estudiante,
                                                # lista con las plazas asignadas a cada estudiante en la solución base, generador aleatorio, límite de tiempo
    """
    Intenta incorporar información del descendiente sin romper la factibilidad
    partiendo de una asignación parental
    """
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("NSGA-III: deadline alcanzada")
    if not _validate_student_assignments(problem, template_assignments):
        return None

    assignments = list(template_assignments)
    owner = _placement_owner(assignments)
    dep_set = _dependency_placement_set(problem)

    # Calcular las cargas de las empresas
    company_load = [0] * problem.n_companies
    for j in assignments:
        company_load[problem.placement_company[j]] += 1

    # Recorrer los estudiantes en orden aleatorio
    order = list(range(problem.n_students))
    rng.shuffle(order)
    for i in order:
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("NSGA-III: deadline alcanzada")

        j_des = desired[i]
        j_cur = assignments[i]
        if not _valid_placement_index(j_des, problem.n_placements) or j_des == j_cur:
            continue

        # --- La plaza deseada ya está ocupada
        if j_des in owner:
            other = owner[j_des]

            # No eliminar una asignación deseada ya conseguida
            if desired[other] == j_des:
                continue

            # Intercambiar estudiantes sin modificar las plazas ocupadas
            assignments[i], assignments[other] = j_des, j_cur
            owner[j_des], owner[j_cur] = i, other
            continue

        # --- La plaza deseada está libre
        if j_cur in dep_set or j_des in dep_set: # Evitar activar o desactivar parcialmente dependencias
            continue

        k_cur = problem.placement_company[j_cur]
        k_des = problem.placement_company[j_des]

        # Permitir cambios entre empresas respetando ambas cuotas
        if k_cur != k_des:
            if (company_load[k_cur] - 1 < problem.company_min[k_cur] or company_load[k_des] + 1 > problem.company_max[k_des]):
                continue

            company_load[k_cur] -= 1
            company_load[k_des] += 1

        # Actualizar las asignaciones
        del owner[j_cur]

        assignments[i] = j_des
        owner[j_des] = i

    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("NSGA-III: deadline alcanzada")

    return assignments if _validate_student_assignments(problem, assignments) else None


def _repair_student_assignments(problem, proposed_assignments, rng, parent1=None, parent2=None, deadline=None, max_transitions=250000, stats=None):
                                # instancia del problema, lista con las plazas que el cromosoma propone asignar a cada estudiante, 
                                # generador aleatorio, vectores estudiante -> plaza de los padres, límite de tiempo, máximo de transiciones, estadísticas de reparación
    """
    Repara la capa estudiante -> plaza respetando las cuotas de empresa y los bloques de dependencias, 
    conservando la mayor cantidad posible de información genética heredada
    """
    def check_deadline():
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("NSGA-III: deadline alcanzada")

    check_deadline()

    # Comprobaciones iniciales
    if len(proposed_assignments) != problem.n_students: # 1 plaza por estudiante
        return None
    if _validate_student_assignments(problem, proposed_assignments): # Si la capa ya es factible, conservarla íntegramente
        check_deadline()
        return list(proposed_assignments)

    # Marcar los genes inválidos como pendientes
    desired = [int(j) if _valid_placement_index(j, problem.n_placements) else -1 for j in proposed_assignments]

    # Recuperar los vectores parentales factibles
    parents = [p for p in (parent1, parent2) if p is not None and _validate_student_assignments(problem, p)]

    # Seleccionar el conjunto definitivo de plazas ocupadas
    occupied = _select_student_placements(problem, desired, parents, rng, deadline=deadline, max_transitions=max_transitions)

    # --- Mecanismo secundario: alineación con plantilla parental
    if occupied is None:
        _count_stat(stats, "template_fallback_attempts")
        best = None
        best_score = -1

        for parent in parents:
            check_deadline()

            aligned = _try_align_student_assignments_with_template(problem, desired, parent, rng, deadline=deadline)
            if aligned is not None:

                # Número de asignaciones propuestas conservadas
                score = sum(a == b for a, b in zip(aligned, desired))
                if score > best_score or (score == best_score and rng.randrange(2) == 0):
                    best = aligned
                    best_score = score

        check_deadline()
        if best is not None:
            _count_stat(stats, "template_fallbacks")
        return best

    # ---Conservar asignaciones propuestas y resolver duplicados
    students_by_placement = {}
    for i, j in enumerate(desired):
        if j in occupied:
            students_by_placement.setdefault(j, []).append(i)

    assignments = [-1] * problem.n_students
    free_placements = set(occupied)
    for j, students in students_by_placement.items():
        check_deadline()
        rng.shuffle(students)

        # En caso de duplicados, priorizar al estudiante con mayor apoyo parental
        i = max(students, key=lambda i: sum(parent[i] == j for parent in parents))
        assignments[i] = j
        free_placements.remove(j)

    # --- Completar pendientes utilizando información parental
    pending_students = [i for i, j in enumerate(assignments) if j == -1]
    rng.shuffle(pending_students)
    unresolved_students = []

    for i in pending_students:
        check_deadline()

        # Recuperar alternativas parentales disponibles
        candidates = sorted({int(parent[i]) for parent in parents if parent[i] in free_placements})
        if candidates:
            j = rng.choice(candidates)

            assignments[i] = j
            free_placements.remove(j)

        else:
            unresolved_students.append(i)

    # --- Completar las asignaciones restantes
    remaining_placements = sorted(free_placements)
    rng.shuffle(remaining_placements)

    if len(remaining_placements) != len(unresolved_students):
        return None

    for i, j in zip(unresolved_students, remaining_placements):
        check_deadline()

        assignments[i] = j

    # Validación final de la capa estudiante -> plaza
    if not _validate_student_assignments(problem, assignments):
        return None

    check_deadline()

    return assignments


def _repair_two_layer_individual(problem, individual, rng, parent1=None, parent2=None, deadline=None, max_transitions=250000, stats=None, student_already_repaired=False):
                                # instancia del problema, cromosoma a reparar, generador aleatorio, padres para usar como plantilla, límite de tiempo, 
                                # máximo de transiciones, estadísticas de reparación, indicador de si la capa estudiante -> plaza ya ha sido reparada    
    """
    Repara las dos capas del cromosoma en orden: estudiante -> plaza y plaza -> profesor.
    Devuelve una Solution factible o None si falla el repair
    """
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("NSGA-III: deadline alcanzada")

    # Comprobar que los cromosomas tienen dos capas
    if len(individual) != 2 or any(len(p) != 2 for p in (parent1, parent2) if p is not None):
        return None

    # Si la capa estudiante-plaza ya está reparada, solo validarla
    if student_already_repaired:
        assignments = list(individual[0])
        if not _validate_student_assignments(problem, assignments):
            raise RuntimeError("Capa estudiante-plaza previamente reparada no válida")
    else:
        # Repair estudiante -> plaza
        assignments = _repair_student_assignments(
            problem,
            individual[0],
            rng,
            parent1=None if parent1 is None else parent1[0],
            parent2=None if parent2 is None else parent2[0],
            deadline=deadline,
            max_transitions=max_transitions,
            stats=stats
        )

    # Contabilizar fallos del repair estudiante-plaza
    if assignments is None:
        _count_stat(stats, "student_repair_failures")
        return None

    # Repair plaza -> profesor
    professors = _repair_professor_assignments(
        problem,
        assignments,
        individual[1],
        rng,
        parent1=None if parent1 is None else parent1[1],
        parent2=None if parent2 is None else parent2[1],
        deadline=deadline
    )

    if professors is None:
        _count_stat(stats, "professor_repair_failures")
        return None

    # Reconstrucción de la solución completa
    sol = individual_to_solution(problem, [assignments, professors])

    if sol is None:
        raise RuntimeError("Las capas reparadas no producen una Solution factible")

    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("NSGA-III: deadline alcanzada")

    return sol


# -----------------------------------------------------------------
# Inicialización de individuos y población
# -----------------------------------------------------------------

def _init_individual(problem, seed=None, deadline=None):
                    # instancia del problema, semilla
    """
    Genera una solución factible usando el generador existente y la convierte en un individuo del GA (DEAP)
    """
    # Genera una solución factible del problema
    sol = generate_random_feasible_fixing(problem, seed=seed, deadline=deadline)

    # Convierte la solución en un individuo DEAP
    return solution_to_individual(sol) # IndividualSIPA factible


# -----------------------------------------------------------------
# Operadores genéticos
# -----------------------------------------------------------------

def _crossover_professor_assignments(problem, occupied_placements, parent1_professors, parent2_professors, rng, deadline=None):
                                    # instancia del problema, conjunto de plazas ocupadas, vectores plaza -> profesor de los padres, generador aleatorio, límite de tiempo
    """
    Genera una asignación plaza -> profesor heredando información genética de ambos padres
    """
    # Inicializar todas las plazas como libres de profesor
    proposed_professors = [-1] * problem.n_placements

    # Recorrer únicamente las plazas ocupadas por el descendiente
    for j in sorted(occupied_placements):
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("NSGA-III: deadline alcanzada")

        # Recuperar los profesores asignados a la plaza j en ambos padres
        t1 = parent1_professors[j]
        t2 = parent2_professors[j]

        # Caso 1: ambos padres coinciden
        if t1 == t2:
            proposed_professors[j] = t1

        # Caso 2: únicamente el segundo padre tiene profesor
        elif t1 == -1:
            proposed_professors[j] = t2

        # Caso 3: únicamente el primer padre tiene profesor
        elif t2 == -1:
            proposed_professors[j] = t1

        # Caso 4: ambos padres tienen profesores diferentes
        else:
            proposed_professors[j] = rng.choice([t1, t2])
    return proposed_professors


def _build_crossover_child(problem, proposed_assignments, parent1, parent2, template_ind, rng, deadline=None, stats=None):
                          # instancia del problema, lista con las plazas que el cromosoma propone asignar a cada estudiante,
                          # padres (cada uno es una lista de dos capas), individuo plantilla para copiar, generador aleatorio, límite de tiempo, estadísticas de reparación
    """
    Construye un descendiente factible a partir de las asignaciones propuestas por el cruce, sin modificar los padres originales
    """
    # Reparar la asignación estudiante -> plaza
    assignments = _repair_student_assignments(problem, proposed_assignments, rng, parent1=parent1[0], parent2=parent2[0], deadline=deadline, stats=stats)

    # Si no se consigue reparar la primera capa, descartar el descendiente
    if assignments is None:
        _count_stat(stats, "student_repair_failures")
        return None

    # Generar la propuesta plaza -> profesor a partir de las plazas ocupadas definitivas del descendiente
    proposed_professors = _crossover_professor_assignments(problem, assignments, parent1[1], parent2[1], rng, deadline=deadline)

    # Reparar y reconstruir la solución completa
    repaired_sol = _repair_two_layer_individual(problem, [assignments, proposed_professors], rng, parent1=parent1, parent2=parent2, deadline=deadline, stats=stats, student_already_repaired=True)    

    # Si no se consigue reparar el cromosoma completo, descartar el hijo
    if repaired_sol is None:
        return None

    # Crear una copia independiente del individuo de referencia
    child = _copy_individual(template_ind)

    # Sincronizar el cromosoma, la solución y las evaluaciones cacheadas
    _update_individual_from_solution(child, repaired_sol)
    return child

def crossover_simple(ind1, ind2, problem, rng, deadline=None, stats=None):
                    # dos individuos padres a cruzar, instancia del problema, generador aleatorio, límite de tiempo, estadísticas de reparación
    """
    Cruza dos individuos mezclando las asignaciones estudiante -> plaza y plaza -> profesor, y repara cada descendiente independientemente
    """
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("NSGA-III: deadline alcanzada")

    # Copiar independientemente las dos capas de los padres
    parent1 = [list(ind1[0]), list(ind1[1])]
    parent2 = [list(ind2[0]), list(ind2[1])]

    # Crear las propuestas estudiante -> plaza de ambos descendientes
    child1_assignments = list(parent1[0])
    child2_assignments = list(parent2[0])

    # Cruce uniforme por máscara aleatoria
    for i in range(problem.n_students):
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("NSGA-III: deadline alcanzada")

        # Intercambiar las asignaciones con probabilidad 0.5
        if rng.random() < 0.5:
            child1_assignments[i], child2_assignments[i] = child2_assignments[i], child1_assignments[i]

    # Construir y reparar el primer descendiente
    child1 = _build_crossover_child(problem, child1_assignments, parent1, parent2, ind1, rng, deadline=deadline, stats=stats)

    # Construir y reparar el segundo descendiente
    child2 = _build_crossover_child(problem, child2_assignments, parent1, parent2, ind2, rng, deadline=deadline, stats=stats)

    return child1, child2


def _check_mutation_deadline(deadline): # límite de tiempo
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("NSGA-III: deadline alcanzada")


def _mutate_student_swap(sol, rng, deadline=None):
                        # solución factible a mutar, generador aleatorio, límite de tiempo
    """
    M1: intercambiar las plazas de dos estudiantes
    """
    _check_mutation_deadline(deadline)

    assignments = list(sol.student_to_placement)
    if len(assignments) < 2:
        return None

    i1, i2 = rng.sample(range(len(assignments)), 2)
    assignments[i1], assignments[i2] = assignments[i2], assignments[i1]
    return [assignments, list(sol.placement_to_professor)]

def _mutate_student_move(sol, rng, deadline=None):
                        # solución factible a mutar, generador aleatorio, límite de tiempo
    """
    M2: trasladar un estudiante y su supervisor a una plaza libre
    """
    problem = sol.problem
    dependent = _dependency_placement_set(problem)

    # Plazas libres que no pertenecen a dependencias
    free = [j for j in range(problem.n_placements) if not sol.placement_filled[j] and j not in dependent]
    free_companies = {problem.placement_company[j] for j in free}

    # Plazas libres en empresas con capacidad disponible
    free_with_capacity = [j for j in free if sol.company_load[problem.placement_company[j]] < problem.company_max[problem.placement_company[j]]]
    destination_companies = {problem.placement_company[j] for j in free_with_capacity}

    # Encontrar estudiantes que pueden cambiar de plaza
    candidates = []
    for i, j in enumerate(sol.student_to_placement):
        _check_mutation_deadline(deadline)

        if j in dependent:
            continue

        k = problem.placement_company[j]
        if (k in free_companies or (sol.company_load[k] > problem.company_min[k] and len(destination_companies) > int(k in destination_companies))):
            candidates.append(i)

    if not candidates:
        return None

    # Seleccionar estudiante
    i = rng.choice(candidates)
    j_old = sol.student_to_placement[i]
    k_old = problem.placement_company[j_old]

    # Obtener destinos factibles
    destinations = [j for j in free if problem.placement_company[j] == k_old 
                    or (sol.company_load[k_old] > problem.company_min[k_old] and sol.company_load[problem.placement_company[j]] < problem.company_max[problem.placement_company[j]])]
    j_new = rng.choice(destinations)

    assignments = list(sol.student_to_placement)
    professors = list(sol.placement_to_professor)

    # Trasladar estudiante y profesor
    assignments[i] = j_new
    professors[j_new] = professors[j_old]
    professors[j_old] = -1

    return [assignments, professors]

def _mutate_student_blocks(sol, rng, deadline=None, max_attempts=30, max_blocks=8):
                          # solución factible a mutar, generador aleatorio, límite de tiempo, máximo de intentos, máximo de bloques a mover
    """
    M3: sustituir grupos completos de plazas sin modificar el resto
    """
    _check_mutation_deadline(deadline)

    problem = sol.problem
    blocks_by_company = _student_blocks_by_company(problem)
    if blocks_by_company is None:
        return None

    blocks = [block for group in blocks_by_company for block in group]
    active = [b for b in blocks if sol.placement_filled[b[0]]]
    inactive = [b for b in blocks if not sol.placement_filled[b[0]]]

    # Bloques de dependencias que pueden iniciar el movimiento
    anchors = [b for b in blocks if len(b) > 1]
    if not active or not inactive or not anchors:
        return None

    # Buscar una combinación equilibrada de bloques
    for _ in range(max_attempts):
        _check_mutation_deadline(deadline)

        anchor = rng.choice(anchors)
        removed = [anchor] if sol.placement_filled[anchor[0]] else []
        added = [] if removed else [anchor]

        # Diferencia entre plazas liberadas y activadas
        delta = sum(map(len, removed)) - sum(map(len, added))

        for _ in range(max_blocks - 1):
            _check_mutation_deadline(deadline)

            pool, selected = ((inactive, added) if delta > 0 else (active, removed))
            candidates = [b for b in pool if b not in selected]
            if not candidates:
                break

            # Favorecer compensaciones dentro de la misma empresa, sin prohibir intercambios entre empresas
            k_anchor = problem.placement_company[anchor[0]]

            same_company = [b for b in candidates if problem.placement_company[b[0]] == k_anchor]
            if same_company and rng.random() < 0.75:
                candidates = same_company

            block = rng.choice(candidates)
            selected.append(block)

            delta += -len(block) if delta > 0 else len(block)
            if delta == 0:
                break

        # No se mantiene el número de plazas ocupadas
        if delta != 0:
            continue

        released = sorted(j for b in removed for j in b)
        opened = sorted(j for b in added for j in b)

        # Comprobar las cuotas resultantes
        company_load = list(sol.company_load)

        for j in released:
            company_load[problem.placement_company[j]] -= 1

        for j in opened:
            company_load[problem.placement_company[j]] += 1

        if any(not problem.company_min[k] <= company_load[k] <= problem.company_max[k] for k in range(problem.n_companies)):
            continue

        # Identificar los estudiantes afectados
        owner = _placement_owner(sol.student_to_placement)
        students = [owner[j] for j in released]

        rng.shuffle(opened)

        assignments = list(sol.student_to_placement)
        professors = list(sol.placement_to_professor)
        professor_load = list(sol.professor_load)

        # Liberar los profesores de las plazas desactivadas
        for j in released:
            professor_load[professors[j]] -= 1
            professors[j] = -1

        # Profesores con capacidad disponible
        available = [t for t in range(problem.n_professors) if professor_load[t] < problem.prof_capacity[t]]

        # Reasignar únicamente los estudiantes afectados
        for i, j in zip(students, opened):
            _check_mutation_deadline(deadline)

            if not available:
                return None

            t = rng.choice(available)

            assignments[i] = j
            professors[j] = t
            professor_load[t] += 1

            if professor_load[t] == problem.prof_capacity[t]:
                available.remove(t)

        return [assignments, professors]

    return None


def _mutate_professor_move(sol, rng, deadline=None):
    """
    M4: cambiar el profesor de una plaza por otro con capacidad
    """
    _check_mutation_deadline(deadline)

    problem = sol.problem

    # Profesores con capacidad disponible
    available = [t for t in range(problem.n_professors) if sol.professor_load[t] < problem.prof_capacity[t]]
    if not available:
        return None

    # Plazas cuyo profesor puede sustituirse
    occupied = [j for j in sol.student_to_placement if len(available) > 1 or sol.placement_to_professor[j] != available[0]]
    if not occupied:
        return None

    j = rng.choice(occupied)
    professors = list(sol.placement_to_professor)

    # Elegir un profesor distinto del actual
    professors[j] = rng.choice([t for t in available if t != professors[j]])
    return [list(sol.student_to_placement), professors]


def _mutate_professor_swap(sol, rng, deadline=None):
    """
    M5: intercambiar dos profesores distintos de plazas ocupadas
    """
    _check_mutation_deadline(deadline)

    occupied = sol.student_to_placement

    # Comprobar que hay al menos dos profesores distintos
    if len({sol.placement_to_professor[j] for j in occupied}) < 2:
        return None

    j1 = rng.choice(occupied)

    professors = list(sol.placement_to_professor)

    # Seleccionar otra plaza supervisada por un profesor distinto
    j2 = rng.choice([j for j in occupied if professors[j] != professors[j1]])

    # Intercambiar profesores
    professors[j1], professors[j2] = professors[j2], professors[j1]
    return [list(occupied), professors]


def mutate_simple(individual, problem, rng, deadline=None, student_mut_prob=0.5, stats=None):
                  # individuo a mutar, instancia del problema, generador aleatorio, límite de tiempo, probabilidad de mutar la capa estudiante -> plaza, estadísticas de mutación
    """
    Selecciona una capa y aplica, como máximo, una mutación factible
    """
    _check_mutation_deadline(deadline)

    if not 0 <= student_mut_prob <= 1:
        raise ValueError("student_mut_prob must be in [0, 1]")

    _count_stat(stats, "mutation_attempts")
    sol = individual.cached_solution

    # Operadores estudiante -> plaza
    student_operators = [_mutate_student_swap, _mutate_student_move, _mutate_student_blocks]

    # Operadores plaza -> profesor
    professor_operators = [_mutate_professor_move, _mutate_professor_swap]

    # Orden aleatorio de los operadores de cada capa
    rng.shuffle(student_operators)
    rng.shuffle(professor_operators)

    # Seleccionar la capa que se intenta mutar primero
    if rng.random() < student_mut_prob:
        operators = student_operators + professor_operators
    else:
        operators = professor_operators + student_operators

    # Probar operadores hasta encontrar una mutación factible
    for operator in operators:
        _check_mutation_deadline(deadline)
        _count_stat(stats, "mutation_operator_attempts")

        proposed = operator(sol, rng, deadline=deadline)
        if proposed is None or proposed == individual:
            continue

        # Reconstruir y validar la solución
        mutated_sol = individual_to_solution(problem, proposed)
        _check_mutation_deadline(deadline)
        if mutated_sol is None:
            raise RuntimeError("Un operador de mutación produjo una propuesta no factible")

        # Sincronizar cromosoma, solución cacheada y fitness
        _update_individual_from_solution(individual, mutated_sol)

        # Identificar el operador aplicado
        m = {_mutate_student_swap: 1,
             _mutate_student_move: 2,
             _mutate_student_blocks: 3,
             _mutate_professor_move: 4,
             _mutate_professor_swap: 5}[operator]

        # Contabilizar la mutación efectiva
        _count_stat(stats, f"mutation_m{m}_count")
        _count_stat(stats, "mutation_student_count" if m <= 3 else "mutation_professor_count")
        _count_stat(stats, "mutation_successes")

        return (individual,)

    # Ningún operador ha producido una mutación factible
    _count_stat(stats, "mutation_no_move")

    return (individual,)


# -----------------------------------------------------------------
# Evaluación y registro en Pareto externo
# -----------------------------------------------------------------

def _evaluate_individual(individual, normalize_student_dist=True, normalize_supervision_dist=True):
                        # individuo a evaluar, booleanos para normalización de objetivos (distancias de estudiantes y supervisores)
    """
    Evalúa el individuo a partir de su Solution cacheada mediante evaluate_solution_multi.
    Si la solución no es válida, devuelve una penalización alta; si lo es, devuelve los cuatro objetivos en el orden esperado por DEAP.
    """
    # Recupera la solución asociada al individuo de su caché para evitar reconstruirla
    sol = getattr(individual, "cached_solution", None)
    if sol is None:
        raise ValueError("Individual has no cached_solution. Repair/init should build it first.")

    # Comprobar sincronización entre cromosoma y solución
    if (len(individual) != 2 or individual[0] != sol.student_to_placement or individual[1] != sol.placement_to_professor):
        raise ValueError("Individual and cached_solution are not synchronized")

    # Comprobar el contexto de evaluación
    context = (normalize_student_dist, normalize_supervision_dist)
    if individual.cached_eval_context != context:
        _invalidate_individual_evaluation(individual)
        individual.cached_eval_context = context

    # Reutilizar la evaluación si sigue siendo válida
    if individual.fitness.valid and individual.cached_multi_eval is not None:
        return individual.fitness.values

    # Evalúa la solución con los cuatro objetivos del modelo
    multi_eval = evaluate_solution_multi(sol, normalize_student_dist=normalize_student_dist, normalize_supervision_dist=normalize_supervision_dist)

    # Sol no válida
    if not multi_eval.get("valid", False):
        # Penalización alta; en principio no debería ocurrir si repair funciona
        individual.cached_multi_eval = multi_eval
        return (-1e18, -1e18, 1e18, 1e18)
    
    # Extrae los cuatro componentes de la evaluación en el orden del fitness DEAP
    c = multi_eval["components"]
    values = (
        float(c["tau_sum"]),
        float(c["eta_sum"]),
        float(c["lbar_sum"]),
        float(c["omega"]),
    )  

    # Guarda la evaluación en caché
    individual.cached_multi_eval = multi_eval

    return values # tupla con los 4 objetivos del fitness


def _register_individual_in_global_pareto(
    individual,                        # individuo ya evaluado
    pareto_set,                        # Pareto actual
    iteration,                         # número de iteración/generación actual
    seed,                              # semilla
    weights,                           # pesos de los objetivos para evaluación escalar (desempate)
    max_pareto_size = None,            # tamaño máximo del Pareto externo (None para ilimitado)
    normalize_student_dist = True,     # booleano para normalización de distancia de estudiantes
    normalize_supervision_dist = True  # booleano para normalización de distancia de supervisores
    ):
    """
    Registra el individuo ya evaluado en el Pareto global externo
    """
    # Obtener copias independientes de la solución y su evaluación
    sol = _copy_solution(individual.cached_solution)
    multi_eval = copy.deepcopy(individual.cached_multi_eval)
    
    # Hace el registro en Pareto usando la función común, pasando la evaluación ya calculada para agilizar
    reg = register_solution_in_pareto(
        sol=sol,
        pareto_set=pareto_set,
        iteration=iteration,
        seed=seed,
        weights=weights,
        max_pareto_size=max_pareto_size,
        normalize_student_dist=normalize_student_dist,
        normalize_supervision_dist=normalize_supervision_dist,
        precomputed_multi_eval=multi_eval,
        precomputed_scalar_eval=None,
    )

    return reg # diccionario con el resultado del registro en Pareto (pareto_set actualizado, valid, was_inserted, removed_count, pruned, evaluation)


# -----------------------------------------------------------------
# Selección de padres
# -----------------------------------------------------------------

def _copy_individual(individual):
                     # objeto IndividualSIPA
    """
    Copia independientemente las dos capas del cromosoma, la solución 
    y sus evaluaciones, sin duplicar Problem
    """
    # Copiar independientemente ambos vectores
    new_ind = creator.IndividualSIPA([list(individual[0]), list(individual[1])])

    # Copiar la solución completa
    new_ind.cached_solution = _copy_solution(individual.cached_solution)

    # Copiar la evaluación cacheada
    new_ind.cached_multi_eval = copy.deepcopy(individual.cached_multi_eval)

    # Conservar el contexto de evaluación
    new_ind.cached_eval_context = individual.cached_eval_context

    # Conservar el fitness si ya está evaluado
    if individual.fitness.valid:
        new_ind.fitness.values = individual.fitness.values

    return new_ind


def _select_parents(population, k, rng, deadline=None):
                   # población actual, número de padres a seleccionar, generador aleatorio
    """
    Selecciona padres mediante torneos binarios usando como criterio el frente no dominado al que pertenece cada individuo.
    Gana el que esté en mejor frente; si ambos están en el mismo, se desempata aleatoriamente
    """
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("NSGA-III: deadline alcanzada")
    
    # Caso población vacía
    if not population:
        return []

    # Construye los frentes no dominados de la población
    fronts = tools.sortNondominated(population, len(population), first_front_only=False)
    
    # Asigna a cada individuo su rango de frente (0 = mejor frente)
    rank = {}
    for r, front in enumerate(fronts):
        for ind in front:
            rank[id(ind)] = r

    selected = []

    # Realiza k torneos binarios para elegir los padres
    for _ in range(k):
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("NSGA-III: deadline alcanzada")
    
        if len(population) == 1:
            winner = population[0]
        else:
            # Toma dos individuos al azar para el torneo
            a, b = rng.sample(population, 2)
            ra = rank[id(a)]
            rb = rank[id(b)]

            # Gana el individuo del mejor frente; en empate, se desempata al azar
            if ra < rb:
                winner = a
            elif rb < ra:
                winner = b
            else:
                winner = a if rng.random() < 0.5 else b
        
        # Añade una copia del ganador para evitar modificar los individuos originales durante la reproducción
        selected.append(_copy_individual(winner))

    return selected # lista con k copias de individuos seleccionados


def _select_survivors_seeded(toolbox, population, k, numpy_rng):
                            # población actual, número de supervivientes a seleccionar, generador aleatorio propio del algoritmo
    """
    Ejecuta la selección NSGA-III utilizando un estado aleatorio propio, sin alterar el estado global de NumPy.
    """
    # Guardar el estado global de NumPy
    previous_state = np.random.get_state()

    try:
        # Cargar el estado aleatorio propio del algoritmo
        np.random.set_state(numpy_rng.get_state())

        # Ejecutar la selección original de DEAP
        return toolbox.select_survivors(population, k)

    finally:
        # Conservar el estado actualizado del algoritmo
        numpy_rng.set_state(np.random.get_state())

        # Restaurar el estado global de NumPy
        np.random.set_state(previous_state)

# -----------------------------------------------------------------
# Configuración del toolbox DEAP
# -----------------------------------------------------------------

def build_deap_toolbox(problem, rng, normalize_student_dist=True, normalize_supervision_dist=True, ref_points_p=5):
                      # instancia del problema, generador aleatorio, booleanos para normalización de objetivos (distancias de estudiantes y supervisores), parámetro generar los puntos de referencia de NSGA-III
    """
    Construye y configura el toolbox de DEAP registrando los operadores del algoritmo (evaluación, cruce, mutación y selección de supervivientes con NSGA-III)
    y generando los puntos de referencia necesarios para la selección de supervivientes NSGA-III
    """
    # Asegura que los tipos de individuo y fitness de DEAP estén definidos
    _ensure_deap_types()

    # Crea el contenedor de operadores de DEAP
    toolbox = base.Toolbox()
    
    # Genera los puntos de referencia uniformes para NSGA-III (4 objetivos)
    ref_points = tools.uniform_reference_points(nobj=4, p=ref_points_p)

    # Registra la función de evaluación del individuo
    toolbox.register("evaluate", _evaluate_individual, normalize_student_dist=normalize_student_dist, normalize_supervision_dist=normalize_supervision_dist)

    # Registra el operador de cruce
    toolbox.register("mate", crossover_simple, problem=problem, rng=rng)

    # Registra el operador de mutación
    toolbox.register("mutate", mutate_simple, problem=problem, rng=rng)

    # Registra la selección de supervivientes (reemplazo) mediante NSGA-III
    toolbox.register("select_survivors", tools.selNSGA3, ref_points=ref_points)

    return toolbox, ref_points
           # objeto Toolbox configurado de DEAP, lista de puntos de referencia generados para NSGA-III


# -----------------------------------------------------------------
# Ejecución principal del algoritmo NSGA-III
# -----------------------------------------------------------------

def _record_professor_inheritance(stats, child, parent1, parent2):
    """
    Registra la conservación de las asignaciones docentes heredadas durante el cruce
    """
    for j in child[0]:
        stats["crossover_occupied_placements"] += 1
        candidates = [t for t in (parent1[1][j], parent2[1][j]) if t != -1]
        
        if candidates:
            stats["heritable_professor_placements"] += 1
        if child[1][j] in candidates:
            stats["inherited_professor_matches"] += 1


def run_nsga3(
    problem,                         # instancia del problema
    weights,                         # pesos de los objetivos para evaluación escalar (desempate)
    population_size=50,              # tamaño de la población inicial
    offspring_size=50,               # número de descendientes por generación
    cx_prob=0.8,                     # probabilidad de cruce
    mut_prob=0.2,                    # probabilidad de mutación
    time_limit_seconds=60,           # límite de tiempo de ejecución
    max_generations=None,            # límite opcional de generaciones
    max_pareto_size=None,            # tamaño máximo del Pareto externo
    base_seed=None,                  # semilla 
    normalize_student_dist=True,     # normalización de distancias de estudiantes
    normalize_supervision_dist=True, # normalización de distancias de supervisión
    ref_points_p=5,                  # parámetro para generar reference points de NSGA-III
    verbose=True,                    # muestra o no información de progreso
    student_mut_prob=0.5,            # probabilidad de mutar la capa estudiante -> plaza frente a la capa plaza -> profesor
    max_stalled_generations=20       # número máximo de generaciones sin mejora en el Pareto externo antes de detenerse
):
    """
    Ejecuta el NSGA-III completo sobre una instancia del problema. 
    Inicializa, evalúa, evoluciona la población por generaciones y mantiene en paralelo un Pareto global externo con las soluciones no dominadas encontradas
    """
        # Validación de probabilidades
    for name, value in (("cx_prob", cx_prob), ("mut_prob", mut_prob), ("student_mut_prob", student_mut_prob)):
        if not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError(f"{name} must be in [0, 1]")

    # Validación de parámetros enteros positivos
    for name, value in (("population_size", population_size), ("offspring_size", offspring_size), ("ref_points_p", ref_points_p)):
        if (not isinstance(value, Integral) or isinstance(value, bool) or value <= 0):
            raise ValueError(f"{name} must be a positive integer")

    # Validación de parámetros opcionales
    for name, value, minimum in (("max_generations", max_generations, 0), ("max_pareto_size", max_pareto_size, 1),
                                 ("max_stalled_generations", max_stalled_generations, 1), ("base_seed", base_seed, 0)):
        if value is not None and (not isinstance(value, Integral) or isinstance(value, bool) or value < minimum):
            raise ValueError(f"Invalid value for {name}")

    # Validación del límite temporal
    if not math.isfinite(time_limit_seconds) or time_limit_seconds <= 0:
        raise ValueError("time_limit_seconds must be finite and > 0")

    # Validación de los pesos
    if not all(math.isfinite(w) for w in (weights.alpha, weights.beta, weights.gamma, weights.delta)):
        raise ValueError("Objective weights must be finite")

    weights.validate()

    # Instante de inicio
    start = time.monotonic()
    deadline = start + time_limit_seconds

    # Inicializar el generador aleatorio propio de Python
    run_seed = (random.SystemRandom().getrandbits(63)if base_seed is None else int(base_seed))
    rng = random.Random(run_seed)

    # Inicializar el generador aleatorio propio de NumPy
    numpy_rng = np.random.RandomState(rng.getrandbits(32))

    # Construye el toolbox DEAP y genera los puntos de referencia de NSGA-III
    toolbox, ref_points = build_deap_toolbox(problem=problem, rng=rng, normalize_student_dist=normalize_student_dist, normalize_supervision_dist=normalize_supervision_dist, ref_points_p=ref_points_p)

    # Inicialización del Pareto, población y contadores
    pareto_set = []
    population = []
    generations, generated, feasible, failures, inserted = 0, 0, 0, 0, 0
    stats = {
        # Inicialización
        "initialization_attempts": 0,
        "initialization_failures": 0,
        "initial_population_size": 0,
        "evaluations": 0,
        "timeouts": 0,

        # Cruce
        "crossover_attempts": 0,
        "crossover_children_attempted": 0,
        "crossover_successes": 0,
        "crossover_changed_children": 0,
        "crossover_children_aborted": 0,

        # Mutación
        "mutation_attempts": 0,
        "mutation_operator_attempts": 0,
        "mutation_successes": 0,
        "mutation_no_move": 0,
        "mutation_student_count": 0,
        "mutation_professor_count": 0,
        "mutation_m1_count": 0,
        "mutation_m2_count": 0,
        "mutation_m3_count": 0,
        "mutation_m4_count": 0,
        "mutation_m5_count": 0,

        # Repair
        "student_repair_failures": 0,
        "professor_repair_failures": 0,
        "template_fallback_attempts": 0,
        "template_fallbacks": 0,

        # Descendientes
        "discarded_offspring": 0,
        "unchanged_offspring": 0,
        "accepted_offspring": 0,

        # Herencia de profesores
        "crossover_occupied_placements": 0,
        "heritable_professor_placements": 0,
        "inherited_professor_matches": 0,

        "completed_generations": 0,
        "stalled_generations": 0,
        "final_population_size": 0
    }

    def evaluate_and_register(ind, iteration, seed):
                              # individuo a evaluar, número de generación actual, semilla
        """
        Evalúa y registra en el Pareto externo únicamente los individuos que necesitan una nueva evaluación
        """
        nonlocal pareto_set, generated, feasible, inserted

        if time.monotonic() >= deadline:
            raise TimeoutError("NSGA-III: deadline alcanzada")

        # Evaluar únicamente individuos que no tengan fitness válido
        if ind.fitness.valid:
            return

        stats["evaluations"] += 1
        values = toolbox.evaluate(ind)

        if (not ind.cached_multi_eval or not ind.cached_multi_eval.get("valid", False) or not all(math.isfinite(v) for v in values)):
            raise RuntimeError("Evaluación de individuo inválida")

        ind.fitness.values = values
        generated += 1
        feasible += 1

        reg = _register_individual_in_global_pareto(
            individual=ind,
            pareto_set=pareto_set,
            iteration=iteration,
            seed=seed,
            weights=weights,
            max_pareto_size=max_pareto_size,
            normalize_student_dist=normalize_student_dist,
            normalize_supervision_dist=normalize_supervision_dist
        )

        if not reg["valid"]:
            raise RuntimeError("Registro de solución inválida en Pareto")
        pareto_set = reg["pareto_set"]

        if reg["was_inserted"]:
            inserted += 1

    # Generación, evaluación y registro de la población inicial
    for idx in range(population_size):
        if time.monotonic() >= deadline:
            break

        seed = run_seed + idx
        stats["initialization_attempts"] += 1

        try:
            ind = _init_individual(problem, seed=seed, deadline=deadline)
            evaluate_and_register(ind, iteration=0, seed=seed)
        except RandomFeasibilityError:
            stats["initialization_failures"] += 1
            failures += 1
            continue
        except TimeoutError:
            stats["timeouts"] += 1
            break

        population.append(ind)

    stats["initial_population_size"] = len(population)

    # ---------------------------------------------------------
    # Bucle generacional principal (selección, cruce, mutación, evaluación y reemplazo hasta cumplir con el criterio de parada)
    # ---------------------------------------------------------
    
    stop_reason = None
    if stats["timeouts"] or time.monotonic() >= deadline:
        stop_reason = "deadline"
    elif not population:
        stop_reason = "empty_population"

    while stop_reason is None:
        if time.monotonic() >= deadline:
            stop_reason = "deadline"
            break

        if max_generations is not None and generations >= max_generations:
            stop_reason = "max_generations"
            break

        generations += 1
        evaluations_before = stats["evaluations"]

        try:
            # Selección de padres
            parents = _select_parents(population, offspring_size, rng, deadline=deadline)
            offspring = []

            # Cruce por parejas
            for i in range(0, len(parents), 2):
                if time.monotonic() >= deadline:
                    raise TimeoutError("NSGA-III: deadline alcanzada")

                parent_pair = parents[i:i + 2]

                # Conservar los cromosomas originales para comparaciones
                parent_genes = [[list(p[0]), list(p[1])] for p in parent_pair]
                pair = parent_pair
                crossed = len(pair) == 2 and rng.random() < cx_prob

                if crossed:
                    stats["crossover_attempts"] += 1
                    stats["crossover_children_attempted"] += 2
                    try:
                        pair = toolbox.mate(parent_pair[0], parent_pair[1], deadline=deadline, stats=stats)
                    except TimeoutError:
                        stats["crossover_children_aborted"] += 2
                        raise

                    # Registrar los resultados del cruce antes de mutar
                    for child in pair:
                        if child is None:
                            continue

                        stats["crossover_successes"] += 1
                        if child not in parent_genes:
                            stats["crossover_changed_children"] += 1

                        _record_professor_inheritance(stats, child, parent_pair[0], parent_pair[1])

                # Procesamiento individual de los descendientes
                for offset, ind in enumerate(pair):
                    if ind is None:
                        stats["discarded_offspring"] += 1
                        failures += 1
                        continue

                    if time.monotonic() >= deadline:
                        raise TimeoutError("NSGA-III: deadline alcanzada")

                    idx = i + offset

                    # Mutación
                    if rng.random() < mut_prob:
                        (ind,) = toolbox.mutate(ind, deadline=deadline, student_mut_prob=student_mut_prob, stats=stats)

                    # Comprobar si el cromosoma final coincide con un padre
                    if crossed:
                        unchanged = ind in parent_genes

                        # Recuperar la evaluación parental si procede
                        if unchanged and not ind.fitness.valid:
                            for parent in parent_pair:
                                if ind == parent:
                                    ind = _copy_individual(parent)
                                    break
                    else:
                        unchanged = ind == parent_genes[offset]

                    # Identificador del descendiente
                    seed = (run_seed + population_size + (generations - 1) * offspring_size + idx)

                    # Evaluar y registrar cuando sea necesario
                    evaluate_and_register(ind, iteration=generations, seed=seed)
                    if unchanged:
                        stats["unchanged_offspring"] += 1

                    # Incorporar descendiente válido
                    offspring.append(ind)
                    stats["accepted_offspring"] += 1

            # No iniciar el reemplazo fuera de plazo
            if time.monotonic() >= deadline:
                raise TimeoutError("NSGA-III: deadline alcanzada")

            # Unión de padres y descendientes válidos
            combined = population + offspring

            if not all(ind.fitness.valid for ind in combined):
                raise RuntimeError("Individuo sin fitness válido")

            # Reemplazo ambiental NSGA-III
            if offspring:
                population = _select_survivors_seeded(toolbox, combined, min(population_size, len(combined)), numpy_rng)
            stats["completed_generations"] += 1

        except TimeoutError:
            stats["timeouts"] += 1
            stop_reason = "deadline"
            break

        # Control de estancamiento
        if stats["evaluations"] == evaluations_before:
            stats["stalled_generations"] += 1
        else:
            stats["stalled_generations"] = 0

        if (max_stalled_generations is not None
                and stats["stalled_generations"] >= max_stalled_generations):
            stop_reason = "stalled"
            break

        # Información de progreso
        if verbose and generations % 5 == 0:
            print(
                f"[gen={generations}] "
                f"generated={generated} feasible={feasible} failures={failures} "
                f"pareto_size={len(pareto_set)}"
            )

    # Calcula el tiempo total de ejecución
    total_time = time.monotonic() - start
    if total_time >= time_limit_seconds:
        stop_reason = "deadline"

    if stop_reason == "deadline" and stats["timeouts"] == 0:
        stats["timeouts"] = 1

    stats["stop_reason"] = stop_reason
    stats["final_population_size"] = len(population)

    # Proporción de asignaciones docentes heredadas
    occupied = stats["crossover_occupied_placements"]
    heritable = stats["heritable_professor_placements"]
    inherited = stats["inherited_professor_matches"]

    stats["inherited_professor_ratio"] = (inherited / occupied if occupied else None)
    stats["inherited_heritable_professor_ratio"] = (inherited / heritable if heritable else None)
    time_overrun = max(0.0, total_time - time_limit_seconds)

    return {
        "pareto_set": pareto_set,
        "population": population,
        "stats": {
            **stats,
            "generations": generations,
            "generated": generated,
            "feasible": feasible,
            "failures": failures,
            "inserted_into_pareto": inserted,
            "pareto_size": len(pareto_set),
            "elapsed_seconds": total_time,
            "population_size": population_size,
            "offspring_size": offspring_size,
            "reference_points": len(ref_points),
            "time_overrun_seconds": time_overrun,
            "run_seed": run_seed,
            "cx_prob": cx_prob,
            "mut_prob": mut_prob,
            "student_mut_prob": student_mut_prob,
            "max_stalled_generations": max_stalled_generations
        }
    } # diccionario con el Pareto externo final, la población final y estadísticas de la ejecución