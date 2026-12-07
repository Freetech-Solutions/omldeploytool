#!/usr/bin/env python3
"""Copia ansible_host y omni_ip_lan desde el state de Terraform al inventario.

Uso, desde cualquier directorio:

    terraform/vultr/sync_inventory.py <tenant | ruta/en/instances | ruta/a/inventory.yml>

Ejemplos:

    ./sync_inventory.py tenants/prod/myagro
    ./sync_inventory.py ../../ansible/instances/tenants/prod/myagro/inventory.yml
    ./sync_inventory.py /ruta/absoluta/a/inventory.yml

Lee `terraform output -json ansible_hosts` del ultimo init (el Space de ese
tenant) y rellena el inventory.yml indicado. No crea hosts ni grupos: si un
nombre del output no esta en el inventario, termina con error.
"""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTANCES_DIR = ROOT / "ansible" / "instances"
TERRAFORM_DIR = ROOT / "terraform" / "vultr"


def fail(message):
    print(message, file=sys.stderr)
    sys.exit(1)


def resolve_inventory(argv):
    if len(argv) != 2 or not argv[1].strip():
        fail("Uso: sync_inventory.py <tenant | ruta/en/instances | ruta/a/inventory.yml>")

    raw = argv[1].strip()
    candidate = Path(raw).expanduser()

    # 1. Ruta directa (absoluta o relativa al directorio actual)
    if candidate.is_file():
        return candidate.resolve()
    if candidate.is_dir():
        inv = candidate / "inventory.yml"
        if inv.is_file():
            return inv.resolve()
        if candidate.is_absolute() or ".." in candidate.parts:
            fail("No existe {0}".format(inv))

    if candidate.is_absolute() or ".." in candidate.parts:
        fail("No existe {0}".format(candidate))

    # 2. Ruta relativa dentro de ansible/instances/ (ej: myagro, tenants/prod/myagro)
    under_instances = INSTANCES_DIR / candidate
    if under_instances.is_file():
        return under_instances.resolve()
    if under_instances.is_dir():
        inv = under_instances / "inventory.yml"
        if inv.is_file():
            return inv.resolve()
        fail("No existe {0}".format(inv))

    expected = (
        under_instances
        if candidate.suffix in (".yml", ".yaml")
        else (under_instances / "inventory.yml")
    )
    fail("No existe {0}".format(expected))


def load_ansible_hosts():
    result = subprocess.run(
        ["terraform", "output", "-json", "ansible_hosts"],
        cwd=TERRAFORM_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        fail(result.stderr.strip() or "terraform output ansible_hosts fallo")
    try:
        hosts = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        fail("terraform output no devolvio JSON: {0}".format(exc))
    if not isinstance(hosts, dict) or not hosts:
        fail("ansible_hosts esta vacio. compute_enabled=false o el state es de otro tenant?")
    return hosts


def fill_inventory(path, hosts):
    lines = path.read_text().splitlines()
    known = set()
    current = None
    current_indent = -1
    out = []
    for line in lines:
        stripped = line.strip()
        indent = len(line) - len(line.lstrip(" "))
        if current is not None and stripped and not stripped.startswith("#") and indent <= current_indent:
            current = None
            current_indent = -1

        name = stripped.rstrip(":").strip()
        if name in hosts and stripped.endswith(":"):
            current = name
            current_indent = indent
            known.add(name)
        elif current and stripped.startswith("ansible_host:"):
            line = "{0}: {1}".format(line.split(":", 1)[0], hosts[current]["ansible_host"])
        elif current and stripped.startswith("omni_ip_lan:"):
            line = "{0}: {1}".format(line.split(":", 1)[0], hosts[current]["omni_ip_lan"])
        out.append(line)

    missing = sorted(set(hosts) - known)
    if missing:
        fail("Estos hosts estan en el state y no en el inventario: {0}".format(", ".join(missing)))
    path.write_text("\n".join(out) + "\n")


def main():
    inventory = resolve_inventory(sys.argv)
    hosts = load_ansible_hosts()
    fill_inventory(inventory, hosts)
    print("Inventario actualizado: {0} ({1} hosts)".format(inventory, len(hosts)))


if __name__ == "__main__":
    main()
