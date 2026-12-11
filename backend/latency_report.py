"""
Print remediation latency per incident from the audit DB.

    python backend/latency_report.py            # all incidents with latency
    python backend/latency_report.py --last 10  # only the most recent 10

Columns: T_total, T_LLM, T_middleware (= T_total - T_LLM), plus drift type and route.
To compare before/after a change, run it before and after and diff the means.
"""
import argparse

import aegis_db


def rows(limit=None) -> list:
    conn = aegis_db.get_connection()
    query = ("SELECT id, drift_type, route, t_total_s, t_llm_s FROM incidents "
             "WHERE t_total_s IS NOT NULL ORDER BY id DESC")
    if limit:
        query += f" LIMIT {int(limit)}"
    data = [dict(r) for r in conn.execute(query)]
    conn.close()
    return list(reversed(data))


def format_table(data: list) -> str:
    lines = [f"{'id':>4}  {'drift':<10} {'route':<10} {'T_total':>9} {'T_LLM':>9} {'T_middleware':>13}"]
    for r in data:
        middleware = max(0.0, r["t_total_s"] - (r["t_llm_s"] or 0.0))
        lines.append(
            f"{r['id']:>4}  {r['drift_type'] or '-':<10} {r['route'] or '-':<10} "
            f"{r['t_total_s']:>8.3f}s {(r['t_llm_s'] or 0.0):>8.3f}s {middleware:>12.3f}s"
        )
    if data:
        n = len(data)
        total = sum(r["t_total_s"] for r in data) / n
        llm = sum((r["t_llm_s"] or 0.0) for r in data) / n
        lines.append(f"{'mean':>4}  {'':<10} {'':<10} {total:>8.3f}s {llm:>8.3f}s {max(0.0, total - llm):>12.3f}s")
    else:
        lines.append("(no incidents with latency recorded)")
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--last", type=int, default=None, help="only the most recent N incidents")
    print(format_table(rows(parser.parse_args().last)))
