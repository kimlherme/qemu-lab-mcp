"""Link every baseline case to the external or native test which exercises it."""
import ast
from pathlib import Path
groups = {
    "scripts/disks.py · exercise": [1,2,3,4,5,7,10,11,12,14,15,16,17,19,20,21,22,24,29,30,31,33,49,50],
    "scripts/limits.py · edge_cases": [6,8,9,32,35],
    "scripts/disks.py · cancellation / storage::tests::accounting_and_failed_copy": [13,18],
    "storage::tests::media_boot_order_and_full_bus": [23],
    "provision::tests::profile_and_seed + scripts/kvm-smoke.py": [25,26,51,69,70,71],
    "scripts/limits.py · transfers + scripts/kvm-smoke.py": [27,28],
    "guest::tests::limits_and_streams + scripts/contract.py": [34],
    "scripts/bench.py · measure": [36,37,38,39,73,76],
    "scripts/contract.py · compare": [40],
    "scripts/provision.py + scripts/kvm-smoke.py": [41,42,43,44],
    "config::tests::names_and_paths": [45,46,47],
    "scripts/limits.py · transfers": [48,74,75,77,78,79],
    "storage::tests::virtual_capacity + accounting_and_failed_copy": [52,53,54,55,68],
    "job::tests::subprocess_boundaries": [56,57,58],
    "provision::tests::image_origin_hash_and_bound + scripts/kvm-smoke.py": [59,60,61,62],
    "provision::tests::invalid_downloads_and_cache_persistence": [63,64,65],
    "config::tests::private_atomic_metadata_and_process_lock": [66,67],
    "guest::tests::limits_and_streams": [72],
}
def cases():
    for file in sorted(Path("tests").glob("test*.py")):
        tree=ast.parse(file.read_text())
        for fn in sorted((n for n in ast.walk(tree) if isinstance(n,ast.FunctionDef) and n.name.startswith("test_")),key=lambda fn:fn.lineno):
            yield fn.name

mapping={i:name for name,indices in groups.items() for i in indices}
names=list(cases())
assert len(names)==len(mapping)==sum(map(len,groups.values()))==79
print("# Python 0.1.0 → Rust 1.0.0\n")
print("Baseline 2c08851. Each row maps a behavior to a test. Several cases share one scenario. The native transport reuses sessions and closes individual channels. Nonzero host command exits are errors. Origin and size checks use synthetic inputs.\n")
print("| # | Python | Rust or external test |\n|---|---|---|")
for i,name in enumerate(names,1):print(f"| {i} | `{name}` | {mapping[i]} |")
