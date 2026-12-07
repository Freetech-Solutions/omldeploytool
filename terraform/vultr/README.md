# Vultr — Terraform

Crea y gestiona las instancias y firewall groups de un tenant en Vultr. Terraform no instala OMniLeads: una vez que las VMs responden por SSH como `omladmin`, el despliegue de la aplicación sigue con Ansible (`ansible/deploy.sh`).

| Capa | Dónde |
| --- | --- |
| Imagen base Debian 13 (opcional) | [`packer/vultr/`](../../packer/vultr/) |
| Instancias y firewall groups | este directorio (`terraform/vultr/`) |
| Aplicación OMniLeads | `ansible/deploy.sh` |

---

## Prerrequisitos previos (en Vultr y DigitalOcean Spaces)

Antes de correr Terraform para un tenant nuevo:

1. **VPC en Vultr** (en la región donde va a vivir el tenant, p. ej. `scl`, `lhr`, `ewr`):
   - Crearla desde el panel o `vultr-cli`.
   - Si vas a usar `backend_vpc_only = true` (recomendado: solo el `edge` con IP pública y el resto privado), adjuntá un **NAT Gateway** a esa VPC para que los nodos privados tengan salida a Internet (pull de imágenes, apt, S3, etc.).
   - La `description` de la VPC debe identificar **una sola VPC** en tu cuenta (Terraform busca por `description` y valida que su región coincida con `region`).
2. **IP reservada para el edge (opcional):** si querés que el edge conserve siempre la misma IP pública aunque se recree, reservá una IPv4 en la misma región y guardá su UUID (`edge_reserved_ip_id`).
3. **SSH key cargada en Vultr:** el nombre exacto en el panel (p. ej. `DeployTool`). `cloud-init` la copia a `omladmin` y deshabilita login como `root`.
4. **API Key de Vultr:** la IP pública de la máquina desde la que corrés Terraform (`deploytool`) tiene que estar autorizada en la ACL de esa key.
5. **Bucket S3 (DigitalOcean Space) para el state:** un Space para ese tenant (el state se guarda bajo la key `terraform/vultr/terraform.tfstate`, distinta de `terraform/digitalocean`).

---

## Paso a paso para desplegar un tenant nuevo

En los ejemplos se usa `tenants/prod/<tenant>` (por ejemplo `tenants/prod/myagro`), bajo `ansible/instances/` (esta carpeta está en `.gitignore` y no se commitea).

### Paso 1 — Crear la carpeta del tenant

```bash
mkdir -p ansible/instances/tenants/prod/<tenant>
```

Dentro de esta carpeta vas a dejar los 4 archivos del tenant (más certificados/credenciales si aplican):

- `backend.hcl` — Space donde se guarda el `terraform.tfstate` del tenant.
- `terraform.tfvars` — región, VPC, firewall y nodos de Vultr.
- `inventory.yml` — inventario Ansible (mismos nombres de host que en `terraform.tfvars`).
- `vars.yml` — overrides de OMniLeads (FQDN, bucket, `omni_ip_wan`, tunings, etc.).

---

### Paso 2 — Crear `backend.hcl`

Partí de `terraform/vultr/backend.hcl.example`:

```bash
cp terraform/vultr/backend.hcl.example ansible/instances/tenants/prod/<tenant>/backend.hcl
```

Completá el nombre del Space del tenant y el endpoint de su región (las credenciales `AWS_ACCESS_KEY_ID` y `AWS_SECRET_ACCESS_KEY` van por variable de entorno, nunca en este archivo):

```hcl
bucket = "<nombre-del-space>"
endpoints = {
  s3 = "https://sfo3.digitaloceanspaces.com"
}
```

---

### Paso 3 — Crear `terraform.tfvars`

Partí de `terraform/vultr/terraform.tfvars.example`:

```bash
cp terraform/vultr/terraform.tfvars.example ansible/instances/tenants/prod/<tenant>/terraform.tfvars
```

Ejemplo completo (layout recomendado **Edge + Data + Compute** con VPC + NAT Gateway):

```hcl
region              = "lhr"                   # misma región que la VPC
os_name             = "Debian 13 x64 (trixie)"
# snapshot_id       = "<uuid>"                # opcional: snapshot de packer/vultr (ignora os_name)
tenant              = "<tenant>"
compute_enabled     = true
extra_tags          = ["<tenant>", "3X"]

vpc_description     = "3.X_London"            # description exacta y única de la VPC
backend_vpc_only    = true                    # true: solo edge con IPv4 pública; el resto sale por NAT
# edge_reserved_ip_id = "<uuid-ip-reservada>" # opcional: IP pública fija para el edge

ssh_key_names       = ["DeployTool"]
ssh_allowed_cidrs   = ["203.0.113.10/32"]     # IP(s) de deploytool / admin

edge_inbound = [
  { protocol = "tcp", port_range = "80", sources = ["0.0.0.0/0"] },
  { protocol = "tcp", port_range = "443", sources = ["0.0.0.0/0"] },
  # Trunks SIP del tenant (usar dirección de red sin bits de host en /23 o /24, o /32)
  { protocol = "udp", port_range = "5060", sources = ["198.51.100.0/24"] },
  # RTPengine: audio WebRTC de agentes + RTP PSTN (0.0.0.0/0 si hay agentes WebRTC desde Internet)
  { protocol = "udp", port_range = "20000-30000", sources = ["0.0.0.0/0"] },
  # Opcional — Google Telephony Platform (voicebot): SIP TLS de vuelta a Kamailio :5061
  # { protocol = "tcp", port_range = "5061", sources = ["74.125.88.128/25"] },
  { protocol = "icmp", port_range = "0", sources = ["0.0.0.0/0"] },
]

# Claves = nombres exactos de hosts en inventory.yml.
# keep = true sobrevive a compute_enabled = false (siempre true en edge y data_statefull).
nodes = {
  mytenant_Edge = {
    size  = "vhp-1c-1gb-amd"
    roles = ["edge"]
    keep  = true
  }
  mytenant_Data = {
    size  = "vhp-1c-2gb-amd"
    roles = ["data_statefull", "data_stateless"]
    keep  = true
  }
  mytenant_AIO_1 = {
    size  = "vhp-2c-4gb-amd"
    roles = ["omlapp_web", "acd", "omlapp_workers", "dialer_workers", "callrec_processor"]
    keep  = false
  }
}
```

**Puntos clave al armar `terraform.tfvars`:**
- **`keep = true` obligatorio** en cualquier nodo que corra `data_statefull` o `edge`. Si dejás `data_statefull` con `keep = false`, apagar el cómputo (`compute_enabled=false`) destruye PostgreSQL.
- **Hostnames:** en Vultr pasan a minúsculas y guiones (`mytenant_Edge` → `mytenant-edge`), pero el inventario Ansible y `sync_inventory.py` usan el nombre exacto de la key (`mytenant_Edge`).
- **CIDRs en `edge_inbound`:** usá siempre la dirección de red correcta (p. ej. `66.97.32.0/24`, no `66.97.32.110/24`) para evitar rechazos o *drift* en la API de Vultr.

---

### Paso 4 — Crear `inventory.yml`

Creá `ansible/instances/tenants/prod/<tenant>/inventory.yml` con los **mismos nombres de host** que declaraste en `nodes` dentro de `terraform.tfvars`. Dejá `ansible_host:` y `omni_ip_lan:` vacíos para que `sync_inventory.py` los complete tras el `apply`:

```yaml
---
all:
  children:
    mytenant_cluster:
      hosts:
        mytenant_Edge:
          ansible_host:
          omni_ip_lan:
        mytenant_Data:
          ansible_host:
          omni_ip_lan:
        mytenant_AIO_1:
          ansible_host:
          omni_ip_lan:

edge:
  hosts:
    mytenant_Edge:

data_statefull:
  hosts:
    mytenant_Data:

data_stateless:
  hosts:
    mytenant_Data:

omlapp_web:
  hosts:
    mytenant_AIO_1:

omlapp_workers:
  hosts:
    mytenant_AIO_1:

dialer_workers:
  hosts:
    mytenant_AIO_1:

acd:
  hosts:
    mytenant_AIO_1:

callrec_processor:
  hosts:
    mytenant_AIO_1:
```

> **Si `backend_vpc_only = true` y `deploytool` está en otra región** (las VPC de Vultr son regionales, por lo que `deploytool` no tiene interfaz directa en la nueva VPC), agregá `ProxyJump` vía el edge en los nodos privados (`mytenant_Data` y `mytenant_AIO_1`) una vez conocida la IP pública del edge:
>
> ```yaml
> ansible_ssh_common_args: '-o StrictHostKeyChecking=accept-new -o ProxyJump=omladmin@<IP_PUBLICA_EDGE>'
> ```
>
> Si `deploytool` está en la **misma región** y adjunto a la misma VPC, llega directo a las IPs privadas sin `ProxyJump`.

---

### Paso 5 — Crear `vars.yml` (y secretos / certificados)

Creá `ansible/instances/tenants/prod/<tenant>/vars.yml` con los parámetros específicos del tenant (hereda todos los defaults de `ansible/group_vars/all/tenants_global.yml`). Revisá también que los secretos referenciados (`vault_*`) existan en `ansible/group_vars/all/vault.yml`.

Ejemplo mínimo de referencia:

```yaml
---
tenant_id: mytenant
fqdn: mytenant.ejemplo.com
TZ: America/Argentina/Cordoba

# IP pública del edge (actualizar tras terraform apply si no usaste IP reservada)
omni_ip_wan: <IP_PUBLICA_EDGE>

# Interfaz LAN de la VPC en Debian/Vultr (verificar con `ip -4 addr` en el edge)
kamailio_webrtc_iface: "{{ vault_vultr_lan_nic }}"
itsp_nodes: "<IP_TRUNK_SIP>:5060"

# Certificados: selfsigned, certbot o custom (si es custom, copiar cert.pem y key.pem a la carpeta del tenant)
certs: selfsigned
# ssl_cert_file_name: cert.pem
# ssl_key_file_name: key.pem

# Object Storage (bucket externo; comentar bucket_url si usás MinIO local en data_statefull)
bucket_url: "{{ vault_digital_ocean_bucket_url }}"
bucket_name: "<bucket-del-tenant>"
bucket_access_key: "{{ vault_digital_ocean_bucket_access_key }}"
bucket_secret_key: "{{ vault_digital_ocean_bucket_secret_key }}"
bucket_region: "{{ vault_digital_ocean_bucket_region }}"

# Ajustar tunings al tamaño real de las VMs (ej. Edge 1c/1GB, Data 1c/2GB, AIO 2c/4GB)
swap_space: 2G
kamailio_shm_size: 128          # en edge de 1 GB RAM, sobreescribir el default global (1024)
kamailio_pkg_size: 16           # en edge de 1 GB RAM, sobreescribir el default global (256)

postgres_shm: 512m
postgres_shared_buffers: 512MB
postgres_effective_cache_size: 1GB
postgres_max_connections: 100
postgres_work_mem: 4MB
postgres_maintenance_work_mem: 64MB
postgres_wal_buffers: 16MB
postgres_max_wal_size: 1GB

scale_redis: true
redis_maxmemory: 512mb          # en Data de 2 GB RAM, sobreescribir el default global (2gb)
redis_maxmemory_policy: noeviction
redis_io_threads: 1
gearman_threads: 2

uwsgi_processes: 2
uwsgi_threads: 2
uwsgi_evil_reload_on_rss: 768

# Deshabilitar callrec_transcriber (Whisper local) en VMs chicas si no se usa STT
callrec_transcriber_enabled: false
```

---

### Paso 6 — Ejecutar Terraform (`init`, `plan`, `apply`)

Exportá las credenciales y apuntá el backend al `backend.hcl` del tenant:

```bash
cd terraform/vultr

export VULTR_API_KEY=...
export AWS_ACCESS_KEY_ID=...      # clave del Space (vault_digital_ocean_bucket_access_key)
export AWS_SECRET_ACCESS_KEY=...  # secret del Space (vault_digital_ocean_bucket_secret_key)

# Usar -reconfigure al cambiar de tenant (NUNCA -migrate-state, para no mezclar states)
terraform init -reconfigure -backend-config=../../ansible/instances/tenants/prod/<tenant>/backend.hcl

terraform plan  -var-file=../../ansible/instances/tenants/prod/<tenant>/terraform.tfvars
terraform apply -var-file=../../ansible/instances/tenants/prod/<tenant>/terraform.tfvars
```

Al terminar, revisá las IPs asignadas:

```bash
terraform output ansible_hosts
```

Si no usaste IP reservada, actualizá `omni_ip_wan` en `vars.yml` (y el registro DNS del `fqdn`) con la IP pública del edge.

---

### Paso 7 — Sincronizar `inventory.yml` y validar SSH / Ansible

Esperá ~1–2 minutos a que termine `cloud-init` (crea el usuario `omladmin`, copia las SSH keys y cierra `root`), y sincronizá las IPs al inventario:

```bash
cd terraform/vultr
./sync_inventory.py tenants/prod/<tenant>
# También acepta path directo al archivo o carpeta:
# ./sync_inventory.py ../../ansible/instances/tenants/prod/<tenant>/inventory.yml
```

Probá acceso SSH y conectividad Ansible antes de desplegar:

```bash
# Directo al edge
ssh omladmin@<IP_PUBLICA_EDGE>

# A nodos privados (si usás ProxyJump porque deploytool está en otra región)
ssh -J omladmin@<IP_PUBLICA_EDGE> omladmin@<IP_PRIVADA_NODO>

# Verificar todos los hosts desde Ansible
cd ../../ansible
ansible all -i instances/tenants/prod/<tenant>/inventory.yml -m ping
```

---

### Paso 8 — Desplegar OMniLeads con Ansible

Desde `ansible/`:

```bash
cd ansible

# Instalación inicial completa
./deploy.sh --action=install --tenant=tenants/prod/<tenant>

# O pasando la ruta absoluta al inventario:
./deploy.sh --action=install --inventory=/ruta/absoluta/ansible/instances/tenants/prod/<tenant>/inventory.yml
```

Para cambios posteriores de configuración o imágenes, usá `--action=update`.

---

## Operación habitual

### Apagado nocturno y encendido matutino

De noche (con el spool de grabaciones de los ACD ya vacío), apagá solo los nodos con `keep = false`:

```bash
cd terraform/vultr
terraform apply -var-file=../../ansible/instances/tenants/prod/<tenant>/terraform.tfvars -var="compute_enabled=false"
```

De mañana, volvé a crearlos y actualizá el inventario + Ansible:

```bash
terraform apply -var-file=../../ansible/instances/tenants/prod/<tenant>/terraform.tfvars
./sync_inventory.py tenants/prod/<tenant>

# Ver qué grupos Ansible volvieron (los de keep = false)
terraform output -raw ansible_limit_when_compute_returns
```

Luego corré Ansible sobre los nodos recreados (y re-aplicá edge si cambiaron IPs privadas de backends). El cron tiene que correr en una máquina que no se destruya.

### Cambiar entre tenants

Siempre inicializar con `-reconfigure` antes de correr `plan`/`apply` en otro tenant:

```bash
terraform init -reconfigure -backend-config=../../ansible/instances/tenants/prod/<otro_tenant>/backend.hcl
```

Un `plan` contra el backend equivocado compara el `tfvars` contra el state del tenant anterior.

### Snapshots de Packer

Para instalar un snapshot propio de [`packer/vultr/`](../../packer/vultr/) en lugar de Debian 13 de catálogo, definí `snapshot_id = "<uuid>"` en el `terraform.tfvars` (misma región que la VPC); `os_name` se ignora automáticamente cuando `snapshot_id` no está vacío.

---

## Notas sobre Firewall y comportamiento de Terraform

- **Firewall groups:** cada instancia acepta un solo firewall group. Los nodos con rol `edge` reciben `<tenant>-edge` (SSH + `edge_inbound`); el resto recibe `<tenant>-ssh` (solo SSH). Vultr filtra **solo entrada pública**: el tráfico interno de la VPC y la salida (incluyendo NAT Gateway) no pasan por estas reglas.
- **Rangos de puertos:** se escriben con guion (`20000-30000`); Terraform los traduce a `20000:30000` para la API de Vultr.
- **Google Telephony Platform (voicebot):** agregar entrada TCP `5061` desde `74.125.88.128/25` (señalización SIP TLS de vuelta a Kamailio). La salida TCP/UDP no se filtra en Vultr (audio de Google en `74.125.39.0/24` puertos `16384-32767`).
- **Qué NO hace un `apply`:**
  - No adopta instancias ya existentes ni crea/borra la VPC (`vpc_description`).
  - `terraform destroy` borra **también** las instancias con `keep = true`. Para pausar cómputo usar `compute_enabled = false`, nunca `destroy`.
  - Sin `edge_reserved_ip_id`, si se destruye el edge cambia tanto su `main_ip` como su `internal_ip` (hay que re-ejecutar `sync_inventory.py`, actualizar `omni_ip_wan`/DNS y volver a correr Ansible).
  - `cloud-init` corre solo en el primer boot (`user_data` está en `ignore_changes`). Un cambio en `ansible/cloud_init_scripts/cloud_init_vultr.yml` no se aplica a instancias ya creadas: requiere reemplazarlas.
