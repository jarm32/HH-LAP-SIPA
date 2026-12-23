# -*- coding: utf-8 -*-
# Lee los frentes Pareto generados por run_general.py en results/pareto/ y calcula el hipervolumen (algoritmo + instancia + run_id)
# Genera hypervolume_comparison.txt y comparative_obj_value_table.txt; CSV opcional.

# Librerías
import argparse
import csv
import glob
import os
import re
import numpy as np

from tools.hypervolume import normalize_for_hypervolume, compute_hypervolume_deap


ALGORITHMS = ["random", "grasp", "hh_lap_v0", "hh_lap_v1", "hh_lap_v2", "nsga3"]

# Se asegura de que existe el directorio
def ensure_dir(path):
    if not os.path.exists(path):
        os.makedirs(path)

# Lee un CSV generado por run_general.py y extrae tau_sum, eta_sum, lbar_sum, omega
def load_pareto_from_csv(filepath):
    """
    Lee un CSV generado por run_general.py y extrae:
    tau_sum, eta_sum, lbar_sum, omega
    """
    points = []

    with open(filepath, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)

        for row in reader:
            tau = float(row["tau_sum"])
            eta = float(row["eta_sum"])
            lbar = float(row["lbar_sum"])
            omega = float(row["omega"])
            points.append([tau, eta, lbar, omega])

    return np.asarray(points, dtype=float)


def load_pareto_from_txt(filepath):
    points = []
    in_pareto = False

    with open(filepath, "r", encoding="utf-8") as f:
        for line in f:
            if "---- PARETO SET ----" in line:
                in_pareto = True
                continue

            if in_pareto and re.match(r"^\s*\[\d+\]", line):
                values = dict(re.findall(
                    r"(\w+)=([-+0-9.eE]+)", line
                ))

                points.append([
                    float(values["tau"]),
                    float(values["eta"]),
                    float(values["lbar"]),
                    float(values["omega"]),
                ])

    if not in_pareto:
        raise ValueError(f"No se encontró el frente Pareto: {filepath}")

    return np.asarray(points, dtype=float).reshape(-1, 4)


def load_pareto(filepath):
    if filepath.endswith(".csv"):
        return load_pareto_from_csv(filepath)

    if filepath.endswith(".txt"):
        return load_pareto_from_txt(filepath)

    raise ValueError(f"Formato no compatible: {filepath}")


# Extrae algoritmo, instancia y run_id de un nombre de archivo generado por run_general.py
def parse_pareto_filename(filepath):
    """
    Espera nombres generados por run_general.py:

    random__problem_instance_ext_200_0__run_00.csv
    nsga3__problem_instance_ext_1000_3__run_29.csv
    hh_lap_v0__problem_instance_ext_1000_0__t1200s__run_00.csv

    Devuelve:
    algorithm, instance_name, run_id, time_budget
    """
    filename = os.path.basename(filepath)
    if filename.endswith(".txt"):
        m = re.fullmatch(
            r"statistics_(.+)_(problem_instance_ext_\d+_\d+)\.txt(?:_local_max_improvements\d+\.txt)?",
            filename
        )

        if not m:
            return None

        aliases = {
            "randomsearch": "random",
            "hh_lap_sipa_v0": "hh_lap_v0",
            "hh_lap_sipa_v1": "hh_lap_v1",
            "hh_lap_sipa_v2": "hh_lap_v2",
        }

        algorithm = aliases.get(m.group(1), m.group(1))
        instance_name = m.group(2) + ".txt"
        time_budget = 300
        run_id = 0

        return algorithm, instance_name, time_budget, run_id

    m = re.match(r"(.+)__(problem_instance_ext_\d+_\d+)(?:__t(\d+)s)?__run_(\d+)\.csv$", filename)

    if not m:
        return None

    algorithm = m.group(1)
    instance_name = m.group(2) + ".txt"
    time_budget = int(m.group(3)) if m.group(3) is not None else None
    run_id = int(m.group(4))

    return algorithm, instance_name, time_budget, run_id

# Extrae el número de estudiantes de un nombre de instancia
def parse_n_students(instance_name):
    m = re.search(r"problem_instance_ext_(\d+)_", instance_name)
    if not m:
        return None
    return int(m.group(1))

# Descubre todos los CSV de Pareto generados por run_general.py, filtrando por algoritmo y tamaño si se especifica
def discover_pareto_files(pareto_dir, algorithms=None, sizes=None, source=None):
    files = []
    if source in (None, "csv"):
        files.extend(glob.glob(os.path.join(pareto_dir, "*.csv")))
    if source in (None, "txt"):
        files.extend(glob.glob(os.path.join(pareto_dir, "*", "statistics", "*.txt")))
        files.extend(glob.glob(os.path.join(pareto_dir, "statistics", "*.txt")))
        files.extend(glob.glob(os.path.join(pareto_dir, "statistics_*.txt")))
    files = sorted(set(files))

    records = []
    seen = {}

    algorithms_set = set(algorithms) if algorithms else None
    sizes_set = set(sizes) if sizes else None

    for filepath in files:
        parsed = parse_pareto_filename(filepath)
        if parsed is None:
            print(f"AVISO: nombre de archivo no reconocido: {filepath}")
            continue

        algorithm, instance_name, time_budget, run_id = parsed
        n_students = parse_n_students(instance_name)

        if algorithms_set is not None and algorithm not in algorithms_set:
            continue

        if sizes_set is not None and n_students not in sizes_set:
            continue

        key = (algorithm, instance_name, time_budget, run_id)
        if key in seen:
            raise ValueError(
                f"Dos archivos corresponden a la misma ejecucion {key}: "
                f"{seen[key]} y {filepath}. Selecciona una sola configuracion."
            )
        seen[key] = filepath

        records.append({
            "algorithm": algorithm,
            "instance": instance_name,
            "time_budget": time_budget,
            "n_students": n_students,
            "run_id": run_id,
            "filepath": filepath,
        })

    return records

# Calcula cotas globales por instancia (Para que los hipervolúmenes de los 30 runs sean comparables, usamos las mismas cotas para todos los algoritmos y todos los runs de una misma instancia)
def compute_instance_bounds(records):
    bounds_by_instance = {}

    keys = sorted(
        set((r["instance"], r["time_budget"]) for r in records),
        key=lambda k: (k[0], k[1] if k[1] is not None else -1),
    )

    for key in keys:
        all_points = []
        for r in records:
            if (r["instance"], r["time_budget"]) != key:
                continue
            points = load_pareto(r["filepath"])
            if len(points) > 0:
                all_points.append(points)

        if not all_points:
            continue

        merged = np.vstack(all_points)
        bounds_by_instance[key] = {
            "mins": merged.min(axis=0),
            "maxs": merged.max(axis=0),
        }

    return bounds_by_instance

# Calcula HV para cada archivo: algoritmo + instancia + run_id
def compute_hypervolume_by_run(records, bounds_by_instance):
    """
    Calcula HV para cada archivo:
    algoritmo + instancia + run_id
    """
    rows = []

    for r in records:
        key = (r["instance"], r["time_budget"])

        if key not in bounds_by_instance:
            hv = 0.0
            n_points = 0
            mins = ["", "", "", ""]
            maxs = ["", "", "", ""]
        else:
            points = load_pareto(r["filepath"])
            n_points = len(points)
            mins = bounds_by_instance[key]["mins"]
            maxs = bounds_by_instance[key]["maxs"]
            if n_points == 0:
                hv = 0.0
            else:
                normalized = normalize_for_hypervolume(points, mins, maxs)
                hv = compute_hypervolume_deap(normalized)

        rows.append({
            "algorithm": r["algorithm"],
            "instance": r["instance"],
            "time_budget": r["time_budget"] if r["time_budget"] is not None else "",
            "n_students": r["n_students"],
            "run_id": r["run_id"],
            "pareto_points": n_points,
            "hypervolume": float(hv),
            "min_tau": float(mins[0]) if not isinstance(mins[0], str) else "",
            "min_eta": float(mins[1]) if not isinstance(mins[1], str) else "",
            "min_lbar": float(mins[2]) if not isinstance(mins[2], str) else "",
            "min_omega": float(mins[3]) if not isinstance(mins[3], str) else "",
            "max_tau": float(maxs[0]) if not isinstance(maxs[0], str) else "",
            "max_eta": float(maxs[1]) if not isinstance(maxs[1], str) else "",
            "max_lbar": float(maxs[2]) if not isinstance(maxs[2], str) else "",
            "max_omega": float(maxs[3]) if not isinstance(maxs[3], str) else "",
        })

    return rows

# Resume HV por algoritmo + instancia.
def compute_summary(by_run_rows):
    """
    Resume HV por algoritmo + instancia.
    """
    groups = {}

    for row in by_run_rows:
        key = (row["algorithm"], row["instance"], row["time_budget"], row["n_students"])

        if key not in groups:
            groups[key] = []

        groups[key].append(float(row["hypervolume"]))

    summary_rows = []

    for key in sorted(groups.keys(), key=lambda k: (k[0], k[1], str(k[2]), k[3])):
        algorithm, instance, time_budget, n_students = key
        values = np.asarray(groups[key], dtype=float)

        summary_rows.append({
            "algorithm": algorithm,
            "instance": instance,
            "time_budget": time_budget,
            "n_students": n_students,
            "n_runs": len(values),
            "mean_hv": float(np.mean(values)),
            "std_hv": float(np.std(values)),
            "min_hv": float(np.min(values)),
            "max_hv": float(np.max(values)),
        })

    return summary_rows

# Escribe un CSV con los fieldnames y rows dados
def write_csv(path, fieldnames, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()

        for row in rows:
            writer.writerow(row)

# Orden y etiquetas utilizados en los informes originales.
DISPLAY_NAMES = {
    "random": "Random", "nsga3": "NSGA-III", "grasp": "GRASP",
    "hh_lap_v0": "HH-LAP-v0", "hh_lap_v1": "HH-LAP-v1",
    "hh_lap_v2": "HH-LAP-v2",
}


def report_algorithms(records, algorithms):
    selected = list(dict.fromkeys(algorithms or []))
    selected.extend(sorted({r["algorithm"] for r in records} - set(selected)))
    return sorted(selected, key=lambda a: (
        list(DISPLAY_NAMES).index(a) if a in DISPLAY_NAMES else len(DISPLAY_NAMES), a))


def instance_order(key):
    instance, budget = key
    m = re.search(r"problem_instance_ext_(\d+)_(\d+)", instance)
    return (-1 if budget in ("", None) else int(budget), int(m.group(1)), int(m.group(2)))


def get_winners(values):
    if not values:
        return [], None
    best = max(values.values())
    return [a for a, v in values.items() if np.isclose(v, best, rtol=0, atol=1e-12)], best


def load_best_objective(filepath):
    """Recupera el mejor valor objetivo escalar del frente de cada run."""
    values = []
    with open(filepath, "r", encoding="utf-8") as f:
        if filepath.endswith(".csv"):
            reader = csv.DictReader(f)
            if "objective_value" not in (reader.fieldnames or []):
                raise ValueError(f"Falta objective_value en {filepath}")
            values = [float(row["objective_value"]) for row in reader]
        else:
            in_pareto = False
            for line in f:
                if "---- PARETO SET ----" in line:
                    in_pareto = True
                    continue
                if in_pareto and re.match(r"^\s*\[\d+\]", line):
                    match = re.search(r"\bobj=([-+0-9.eE]+)", line)
                    if match is None:
                        raise ValueError(f"Falta obj en {filepath}: {line.strip()}")
                    values.append(float(match.group(1)))
    if not values:
        print(f"AVISO: frente vacio, sin objective_value: {filepath}")
        return None
    if not np.isfinite(values).all():
        raise ValueError(f"objective_value no finito en {filepath}")
    return max(values)


def write_hypervolume_comparison(path, summary_rows, bounds_by_instance, algorithms):
    """Mismo formato que hypervolume_comparison.txt de los tests originales."""
    groups = {}
    for r in summary_rows:
        key = (r["instance"], r["time_budget"])
        groups.setdefault(key, {})[r["algorithm"]] = r
    multiple_budgets = len({key[1] for key in groups}) > 1

    def fmt_bounds(values):
        return "[" + " ".join(f"{v:.6f}" for v in values) + "]"

    with open(path, "w", encoding="utf-8") as f:
        for (instance, budget) in sorted(groups, key=instance_order):
            rows = groups[(instance, budget)]
            values = {a: rows[a]["mean_hv"] for a in algorithms if a in rows}
            winners, best = get_winners(values)
            f.write("\n=== HYPERVOLUME COMPARISON ===\n")
            f.write(f"Instance: {instance}\n")
            if multiple_budgets:
                f.write(f"Time budget: {budget if budget not in ('', None) else 'unknown'}\n")
            f.write(f"Best algorithm: {', '.join(winners)} ({best:.6f})\n\n")
            bounds = bounds_by_instance.get((instance, None if budget == "" else budget))
            if bounds is not None:
                f.write(f"Global mins: {fmt_bounds(bounds['mins'])}\n")
                f.write(f"Global maxs: {fmt_bounds(bounds['maxs'])}\n")
            else:
                f.write("Global mins: --\nGlobal maxs: --\n")
            for a in algorithms:
                if a not in rows:
                    f.write(f"{a}: HV = --\n")
                else:
                    n = rows[a]["n_runs"]
                    suffix = f" (mean of {n} runs)" if n > 1 else ""
                    f.write(f"{a}: HV = {values[a]:.6f}{suffix}\n")


def write_objective_comparison(path, records, algorithms):
    """Tabla original: max objective_value por run y media de esos maximos."""
    groups = {}
    for r in records:
        key = (r["instance"], r["time_budget"])
        values = groups.setdefault(key, {}).setdefault(r["algorithm"], [])
        best = load_best_objective(r["filepath"])
        if best is not None:
            values.append(best)
    budgets = sorted({key[1] for key in groups}, key=lambda t: -1 if t in ("", None) else int(t))
    headers = ["Instancia"] + [DISPLAY_NAMES.get(a, a) for a in algorithms] + ["Mejor"]
    with open(path, "w", encoding="utf-8") as f:
        for budget in budgets:
            if len(budgets) > 1:
                f.write(f"\nTime budget: {budget if budget not in ('', None) else 'unknown'}\n")
            table = []
            for key in sorted((k for k in groups if k[1] == budget), key=instance_order):
                instance = key[0]
                by_algorithm = groups[key]
                values = {a: float(np.mean(by_algorithm[a])) for a in algorithms
                          if by_algorithm.get(a)}
                winners, _ = get_winners(values)
                short_id = instance.removeprefix("problem_instance_ext_").removesuffix(".txt")
                table.append([short_id] + [f"{values[a]:.2f}" if a in values else "--"
                                           for a in algorithms] +
                             [", ".join(DISPLAY_NAMES.get(a, a) for a in winners) or "--"])
            widths = [max(len(v) for v in col) for col in zip(headers, *table)]
            def line(row):
                return "   ".join(v.ljust(w) for v, w in zip(row, widths)).rstrip()
            f.write(line(headers) + "\n")
            f.write("-" * len(line(headers)) + "\n")
            last_size = None
            for row in table:
                size = row[0].split("_")[0]
                if last_size is not None and size != last_size:
                    f.write("\n")
                f.write(line(row) + "\n")
                last_size = size
            if any(len(v) > 1 for k, g in groups.items() if k[1] == budget for v in g.values()):
                f.write("\nValores: media del maximo objective_value por run (runs con frente no vacio).\n")


def main():
    # Argumentos de la llamada
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--results_dir",
        default="results",
        help="Carpeta results generada por run_general.py",
    )

    parser.add_argument(
        "--algorithms",
        nargs="*",
        default=ALGORITHMS,
        help="Algoritmos a incluir",
    )

    parser.add_argument(
        "--sizes",
        nargs="*",
        type=int,
        default=None,
        help="Tamaños a incluir. Ejemplo: --sizes 200 400 600",
    )

    parser.add_argument(
        "--source",
        choices=["csv", "txt"],
        default="csv",
        help="Formato de los resultados de entrada",
    )

    parser.add_argument(
        "--write_csv",
        action="store_true",
        help="Genera adicionalmente los CSV de hipervolumen (opcional).",
    )

    args = parser.parse_args()
    base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    
    results_dir = args.results_dir
    if not os.path.isabs(results_dir):
        results_dir = os.path.join(base_dir, results_dir)

    if args.source == "csv":
        pareto_dir = os.path.join(results_dir, "pareto")
    else:
        pareto_dir = results_dir
    output_dir = os.path.join(results_dir, "hypervolume")

    ensure_dir(output_dir)

    records = discover_pareto_files(
        pareto_dir=pareto_dir,
        algorithms=args.algorithms,
        sizes=args.sizes,
        source=args.source,
    )

    if not records:
        raise ValueError("No se encontraron archivos de Pareto en {}".format(pareto_dir))

    missing = sorted(set(args.algorithms or []) - {r["algorithm"] for r in records})
    if missing:
        print("AVISO: algoritmos sin resultados: " + ", ".join(missing))

    bounds_by_instance = compute_instance_bounds(records)

    by_run_rows = compute_hypervolume_by_run(records, bounds_by_instance)
    summary_rows = compute_summary(by_run_rows)

    by_run_path = os.path.join(output_dir, "hypervolume_by_run.csv")
    summary_path = os.path.join(output_dir, "hypervolume_summary.csv")
    hv_txt_path = os.path.join(output_dir, "hypervolume_comparison.txt")
    obj_txt_path = os.path.join(output_dir, "comparative_obj_value_table.txt")

    by_run_fields = [
        "algorithm",
        "instance",
        "time_budget",
        "n_students",
        "run_id",
        "pareto_points",
        "hypervolume",
        "min_tau",
        "min_eta",
        "min_lbar",
        "min_omega",
        "max_tau",
        "max_eta",
        "max_lbar",
        "max_omega",
    ]

    summary_fields = [
        "algorithm",
        "instance",
        "time_budget",
        "n_students",
        "n_runs",
        "mean_hv",
        "std_hv",
        "min_hv",
        "max_hv",
    ]

    algorithms = report_algorithms(records, args.algorithms)
    write_hypervolume_comparison(hv_txt_path, summary_rows, bounds_by_instance, algorithms)
    write_objective_comparison(obj_txt_path, records, algorithms)
    print("Hypervolume comparison saved in: {}".format(hv_txt_path))
    print("Objective value comparison saved in: {}".format(obj_txt_path))

    if args.write_csv:
        write_csv(by_run_path, by_run_fields, by_run_rows)
        write_csv(summary_path, summary_fields, summary_rows)
        print("Hypervolume by run saved in: {}".format(by_run_path))
        print("Hypervolume summary saved in: {}".format(summary_path))


if __name__ == "__main__":
    main()