"""Aggregate recorded projection only, keeping safety and resolution outside coverage."""
import csv
import json
from collections import Counter
from eval.ai_reliability.v2.retrieve import OUT, CORPUS


def main():
    for split in CORPUS:
        matrix = {}
        paired = {}
        failures = []
        with (OUT / f"{split}.projection.jsonl").open(encoding="utf8") as stream:
            for line in stream:
                row = json.loads(line)
                key = tuple(row[k] for k in ("branch", "kind", "sector", "language", "category"))
                key += (row["traces"][-1]["outcome"],)
                counter = matrix.setdefault(key, Counter())
                counter.update(total=1, decision=int(row["decision"]), prompt=int(row["prompt"]))
                if row["branch"] == "baseline":
                    paired[row["id"]] = row["decision"]
                elif row["solvable"] and not row["decision"]:
                    failures.append([row["id"], row["kind"], paired[row["id"]]])
        with (OUT / f"{split}.matrix.csv").open("w", newline="", encoding="utf8") as file:
            writer = csv.writer(file)
            writer.writerow(("branch","source","sector","language","category","last_route","n","decision","prompt"))
            for key, counts in sorted(matrix.items()):
                writer.writerow((*key, counts["total"], counts["decision"], counts["prompt"]))
        (OUT / f"{split}.missing.json").write_text(json.dumps(failures), encoding="utf8")
        print(split, len(failures), "missing,", sum(f[-1] for f in failures), "regressions")


if __name__ == "__main__":
    main()
