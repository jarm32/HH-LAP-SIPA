# Algoritmo genético multiobjetivo (NSGA-III) que genera y evoluciona soluciones factibles del problema, aplicando
# cruce, mutación y repair, y evaluándolas según los objetivos del modelo

# ----------------------------
# Imports
# ----------------------------
import copy
import random
import time
from deap import base, creator, tools
from numbers import Integral

from metaheuristics.scripts.random_feasible_fixing import generate_random_feasible_fixing, _assign_professors_with_repair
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

    # Actualizar las dos capas del cromosoma
    individual[:] = [student_genes, professor_genes]

    # Guardar una copia independiente de la solución
    individual.cached_solution = _copy_solution(sol)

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


def _reset_professor_assignment(sol): # objeto Solution
    """
    Borra la parte de la solución que asigna plazas a profesores
    """
    # Marca todas las plazas como no asignadas a ningún profesor y reinicia las cargas
    sol.placement_to_professor = [-1] * sol.problem.n_placements
    sol.professor_load = [0] * sol.problem.n_professors


def _build_solution_from_assignment_vector(problem, assignments, rng, deadline=None): # individual_to_solution
                                          # instancia del problema, lista de longitud n_students con la plaza asignada a cada estudiante, generador aleatorio 
    """
    Reconstruye una Solution completa a partir de un vector student_to_placement, comprobando primero sea viable. 
    
    En caso positivo, reconstruye la capa [plaza -> profesor] y devuelve la solución final si pasa todas las validaciones.
    En caso negativo, devuelve None
    """
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("NSGA-III: deadline alcanzada")
    
    # Validaciones básicas del vector
    if len(assignments) != problem.n_students: # 1 plaza por estudiante
        return None
    if any(j < 0 or j >= problem.n_placements for j in assignments): # Todas las plazas son índices válidos
        return None
    if len(set(assignments)) != len(assignments): # No hay plazas repetidas
        return None

    # Crea una solución vacía
    sol = Solution(problem)

    # Carga en la solución la asignación [estudiante -> plaza] y actualiza estructuras auxiliares
    for i, j in enumerate(assignments):
        sol.student_to_placement[i] = j
        sol.placement_filled[j] = True
        k = problem.placement_company[j]
        sol.company_load[k] += 1

    # Comprueba que cada empresa respete sus mínimos y máximos
    for k in range(problem.n_companies):
        if sol.company_load[k] < problem.company_min[k]:
            return None
        if sol.company_load[k] > problem.company_max[k]:
            return None

    # Comprueba que no haya bloques de dependencias parcialmente ocupados
    if not sol.dependencies_ok():
        return None

    # Reconstrucción de la capa [plaza -> profesor]

    # Limpia cualquier asignación previa de profesores
    _reset_professor_assignment(sol)

    # Intenta asignar un profesor a cada plaza ocupada respetando capacidades
    ok = _assign_professors_with_repair(problem, sol, rng, deadline=deadline)
    if not ok:
        return None

    # Validación global final de toda la solución
    if not sol.validate():
        return None

    return sol # Solution válida si puede construirla


# ---------------------------------------------------------------
# Utilidades de repair del cromosoma
# ---------------------------------------------------------------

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


def _try_align_assignments_with_template(problem, desired, template_sol, rng):
                                        # instancia del problema, lista con las plazas que el cromosoma propone asignar a cada estudiante,
                                        # solución factible base sobre la que se intenta trabajar, generador aleatorio
    """
    Parte de una solución factible base y trata de incorporar información del individuo
    sin romper factibilidad estructural.

    Lo hace usando dos movimientos (leves):
    - Si la plaza deseada ya está en la solución base, intercambia estudiantes
    - Si no, solo permite sustituciones en las que la plaza actual y la plaza deseada pertenezcan a la misma empresa, y no estén en dependencias
    """
    assignments = list(template_sol.student_to_placement) # Solución base
    owner = _placement_owner(assignments) # Diccionario placement -> student
    dep_set = _dependency_placement_set(problem) # Plazas en dependencias

    # Recorremos los estudiantes en orden aleatorio
    order = list(range(problem.n_students))
    rng.shuffle(order)

    # Para cada estudiante, alinea su plaza asignada con la plaza deseada por el cromosoma
    for i in order:
        j_des = desired[i]

        # Se ignoran genes que no representen una plaza válida
        if not isinstance(j_des, int):
            continue
        if j_des < 0 or j_des >= problem.n_placements:
            continue

        j_cur = assignments[i] # Misma plaza que tengo asignada en la solución base
        if j_des == j_cur:
            continue

        # Caso 1 --> la plaza deseada ya está ocupada en la solución base --> swap de estudiantes para acercar la asignación al cromosoma sin cambiar el conjunto de plazas ocupadas
        if j_des in owner:
            other = owner[j_des]
            if other == i:
                continue

            assignments[i], assignments[other] = assignments[other], assignments[i]
            owner[assignments[i]] = i
            owner[assignments[other]] = other
            continue

        # Caso 2 --> la plaza deseada no está ocupada en la solución base --> solo se permite el cambio si no rompe restricciones (misma empresa, no dependencias)
        same_company = problem.placement_company[j_cur] == problem.placement_company[j_des]
        both_nondep = (j_cur not in dep_set) and (j_des not in dep_set)

        if same_company and both_nondep:
            del owner[j_cur]
            assignments[i] = j_des
            owner[j_des] = i

    return assignments # lista de plazas asignadas a cada estudiante más cercana a la deseada


def repair_individual(problem, individual, rng, template_sol = None, seed = None, deadline=None):
                     # instancia del problema, cromosoma a reparar, generador aleatorio, solución factible base para intentar alinear, semilla
    """
    Repara un individuo utilizando primero la plantilla
    heredada y generando alternativas solo si es necesario
    """
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("NSGA-III: deadline alcanzada")
    
    # Conversión del individuo a plazas deseadas
    desired = []
    for x in individual:
        try:
            desired.append(int(x))
        except (ValueError, TypeError, OverflowError):
            desired.append(-1)

    # Intentar construir directamente el cromosoma resultante
    repaired = _build_solution_from_assignment_vector(problem, desired, rng, deadline=deadline)
    if repaired is not None:
        return repaired

    # Primero intenta plantilla heredada
    if template_sol is not None:
        assignments = _try_align_assignments_with_template(problem, desired, template_sol, rng)
        repaired = _build_solution_from_assignment_vector(problem, assignments, rng, deadline=deadline)
        
        if repaired is not None:
            return repaired

    # Genera plantillas auxiliares solo cuando sean necesarias
    for extra in range(3):
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("NSGA-III: deadline alcanzada")

        local_seed = None if seed is None else seed + 1000 + extra

        base_sol = generate_random_feasible_fixing(problem, seed=local_seed, deadline=deadline)
        assignments = _try_align_assignments_with_template(problem, desired, base_sol, rng)
        repaired = _build_solution_from_assignment_vector(problem, assignments, rng, deadline=deadline)

        if repaired is not None:
            return repaired

    # Último recurso --> Si ninguna plantilla funciona, se devuelve una solución factible nueva
    fallback_seed = None if seed is None else seed + 999999

    return generate_random_feasible_fixing(problem, seed=fallback_seed, deadline=deadline) # Solución factible garantizada, aunque sin relación con el individuo original (generada de nuevo)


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

def crossover_simple(ind1, ind2, problem, rng, seed = None, deadline=None):
                    # dos individuos padres a cruzar, instancia del problema, generador aleatorio, semilla
    """
    Cruza dos individuos mezclando los genes de los padres con una máscara aleatoria y repara los descendientes resultantes
    """
    # Recupera las soluciones de los padres cacheadas para usarlas como plantilla en el repair
    parent1_sol = getattr(ind1, "cached_solution", None)
    parent2_sol = getattr(ind2, "cached_solution", None)

    # Copia temporal de los genes de ambos padres para el cruce
    child1_genes = list(ind1)
    child2_genes = list(ind2)

    # Cruce (por máscara aleatoria) --> para cada estudiante, decide de qué padre hereda
    for i in range(len(child1_genes)):
        if rng.random() < 0.5:
            child1_genes[i], child2_genes[i] = child2_genes[i], child1_genes[i]

    # Repara ambos cromosomas descendientes para obtener soluciones válidas
    child1_sol = repair_individual(problem=problem, individual=child1_genes, rng=rng, template_sol=parent1_sol, seed=seed, deadline=deadline)
    child2_sol = repair_individual(problem=problem, individual=child2_genes, rng=rng, template_sol=parent2_sol, seed=None if seed is None else seed + 1, deadline=deadline)

    # Sustituye el contenido de los individuos por los genes reparados
    ind1[:] = list(child1_sol.student_to_placement)
    ind2[:] = list(child2_sol.student_to_placement)

    # Actualiza la caché de solución y borra la de evaluación
    ind1.cached_solution = child1_sol
    ind2.cached_solution = child2_sol
    ind1.cached_multi_eval = None
    ind2.cached_multi_eval = None

    # Invalida el fitness anterior, ya que los individuos han cambiado
    if ind1.fitness.valid:
        del ind1.fitness.values
    if ind2.fitness.valid:
        del ind2.fitness.values

    return ind1, ind2 # los dos individuos descendientes modificados


def mutate_simple(individual, problem, rng, seed = None, deadline=None):
                 # cromosoma/individuo a mutar, instancia del problema, generador aleatorio, semilla
    """
    Aplica una mutación sencilla al cromosoma. Después aplica repair y actualiza la caché y el fitness
    """
    # Copia temporal del cromosoma
    mutated = list(individual)

    # Mutación --> o bien intercambia dos estudiantes, o bien cambia la plaza deseada de uno de ellos por otra aleatoria
    if len(mutated) >= 2 and rng.random() < 0.5:
        i, j = rng.sample(range(len(mutated)), 2)
        mutated[i], mutated[j] = mutated[j], mutated[i]
    else:
        i = rng.randrange(len(mutated))
        mutated[i] = rng.randrange(problem.n_placements)

    # Usa la solución actual como plantilla para el repair
    template_sol = getattr(individual, "cached_solution", None)
    
    # Repara el cromosoma mutado para obtener una solución válida
    repaired_sol = repair_individual(problem=problem, individual=mutated, rng=rng, template_sol=template_sol, seed=seed, deadline=deadline)

    # Sustituye el individuo por el resultado reparado
    individual[:] = list(repaired_sol.student_to_placement)
    individual.cached_solution = repaired_sol
    individual.cached_multi_eval = None

    # Invalida el fitness anterior
    if individual.fitness.valid:
        del individual.fitness.values

    return (individual,) #individuo mutado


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
    # Recupera la solución y la evaluación cacheadas en el individuo
    sol = individual.cached_solution
    multi_eval = getattr(individual, "cached_multi_eval", None)
    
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
    verbose=True                     # muestra o no información de progreso
):
    """
    Ejecuta el NSGA-III completo sobre una instancia del problema. 
    Inicializa, evalúa, evoluciona la población por generaciones y mantiene en paralelo un Pareto global externo con las soluciones no dominadas encontradas
    """
    # Validaciones básicas de parámetros
    if time_limit_seconds <= 0:
        raise ValueError("time_limit_seconds must be > 0")
    if population_size <= 0:
        raise ValueError("population_size must be > 0")
    if offspring_size <= 0:
        raise ValueError("offspring_size must be > 0")

    # Valida los pesos de la función objetivo escalar auxiliar para desempate
    weights.validate()

    # Instante de inicio
    start = time.monotonic()
    deadline = start + time_limit_seconds

    # Inicializa el generador aleatorio global del algoritmo
    rng = random.Random(base_seed)

    # Construye el toolbox DEAP y genera los puntos de referencia de NSGA-III
    toolbox, ref_points = build_deap_toolbox(problem=problem, rng=rng, normalize_student_dist=normalize_student_dist, normalize_supervision_dist=normalize_supervision_dist, ref_points_p=ref_points_p)

    # Inicialización del Pareto, población y contadores
    pareto_set = []
    population = []
    generations, generated, feasible, failures, inserted = 0, 0, 0, 0, 0

    # Generación, evaluación y registro progresivo de la población inicial
    for idx in range(population_size):
        if time.monotonic() >= deadline:
            break

        seed = None if base_seed is None else base_seed + idx

        # Genera un individuo factible
        try:
            ind = _init_individual(problem, seed=seed, deadline=deadline)
        except TimeoutError:
            break

        # No iniciar una evaluación fuera de plazo
        if time.monotonic() >= deadline:
            break

        # Evalúa el individuo
        values = toolbox.evaluate(ind)
        if not ind.cached_multi_eval.get("valid", False):
            failures += 1
            continue

        # Guarda el fitness y actualiza contadores
        ind.fitness.values = values
        generated += 1
        feasible += 1

        # Registra el individuo en el Pareto externo
        reg = _register_individual_in_global_pareto(individual=ind, pareto_set=pareto_set, iteration=0, seed=seed, weights=weights, max_pareto_size=max_pareto_size, 
                                                    normalize_student_dist=normalize_student_dist,normalize_supervision_dist=normalize_supervision_dist)
        pareto_set = reg["pareto_set"]

        if reg["was_inserted"]:
            inserted += 1

        # Incorpora el individuo evaluado a la población
        population.append(ind)

    # ---------------------------------------------------------
    # Bucle generacional principal (selección, cruce, mutación, evaluación y reemplazo hasta cumplir con el criterio de parada)
    # ---------------------------------------------------------
    while population:
        # Criterios de parada
        if time.monotonic() >= deadline:
            break
        if max_generations is not None and generations >= max_generations:
            break
        generations += 1

        try:
            # Selección de padres
            parents = _select_parents(population, offspring_size, rng, deadline=deadline)
            offspring = []

            # Aplica cruce por parejas con probabilidad cx_prob
            for i in range(0, len(parents), 2):
                if time.monotonic() >= deadline:
                    raise TimeoutError("NSGA-III: deadline alcanzada")
                pair = parents[i:i + 2]

                if len(pair) == 2 and rng.random() < cx_prob:
                    seed = None if base_seed is None else (base_seed + generations * 100000 + i)
                    toolbox.mate(pair[0], pair[1], seed=seed, deadline=deadline)

                # Mutación, evaluación y registro individual
                for offset, ind in enumerate(pair):
                    if time.monotonic() >= deadline:
                        raise TimeoutError("NSGA-III: deadline alcanzada")
                    idx = i + offset

                    # Mutación
                    if rng.random() < mut_prob:
                        seed = None if base_seed is None else (base_seed + generations * 200000 + idx)
                        toolbox.mutate(ind, seed=seed, deadline=deadline)

                    # No iniciar evaluaciones fuera de plazo
                    if time.monotonic() >= deadline:
                        raise TimeoutError("NSGA-III: deadline alcanzada")

                    # Evaluar únicamente individuos modificados
                    if not ind.fitness.valid:
                        values = toolbox.evaluate(ind)
                        if not ind.cached_multi_eval.get("valid", False):
                            failures += 1
                            continue

                        ind.fitness.values = values
                        generated += 1
                        feasible += 1

                        # Registro en el Pareto externo
                        reg = _register_individual_in_global_pareto(
                            individual=ind,
                            pareto_set=pareto_set,
                            iteration=generations,
                            seed=None if base_seed is None else (base_seed + generations * 1000 + idx),
                            weights=weights,
                            max_pareto_size=max_pareto_size,
                            normalize_student_dist=normalize_student_dist,
                            normalize_supervision_dist=normalize_supervision_dist,
                        )

                        pareto_set = reg["pareto_set"]
                        if reg["was_inserted"]:
                            inserted += 1

                    # Incorporar descendiente válido
                    offspring.append(ind)

            # No iniciar el reemplazo fuera de plazo
            if time.monotonic() >= deadline:
                break

            # Reemplazo ambiental NSGA-III
            combined = population + offspring
            population = toolbox.select_survivors(combined, population_size)

        except TimeoutError:
            # Conservar el Pareto acumulado y finalizar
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

    return {
        "pareto_set": pareto_set,
        "population": population,
        "stats": {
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
        },
    } # diccionario con el Pareto externo final, la población final y estadísticas de la ejecución