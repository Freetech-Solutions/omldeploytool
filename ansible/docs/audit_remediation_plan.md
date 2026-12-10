# Plan de Remediación Priorizado — Auditoría Ansible OMniLeads 3.0 (Podman / Quadlet)

> **Alcance auditado:** `ansible/` completo (playbooks, `group_vars`, `deploy.sh`, `ansible.cfg`, 27 roles, scripts de CI/bootstrap y `cloud_init_scripts`).
> **Objetivo:** Eliminar *race conditions*, errores de ciclo de vida Podman/Quadlet, fallos en *fresh deploy*, *upgrades*, *config changes*, *reboots* y despliegues *cluster/multi-tenant*, organizando las correcciones en bloques de entrega (PRs) seguros y verificables.

---

## 1. Resumen Ejecutivo

La auditoría identificó **10 *race conditions* (`RC-1` a `RC-10`)** y **57 bugs (`BUG-1` a `BUG-57`)** que responden a 6 causas raíz sistémicas:

1. **Ciclo de vida Quadlet / systemd:** uso de `enabled: true` en unidades generadas/transientes, ausencia de `[Install]` en plantillas `@.container`, omisión del sufijo `.network`, y `teardown` de pods con nombre erróneo (`<pod>` en lugar de `systemd-<pod>`).
2. **Orquestación de handlers y *readiness*:** reinicios diferidos de pods de datos al final del play (o en `flush_handlers` de roles posteriores) sin esperar disponibilidad real de PostgreSQL (TCP), Redis, Gearman o Asterisk ARI/AMI, provocando dobles reinicios y carreras con `BindsTo`.
3. **Mutaciones destructivas sin resguardo ni exclusión mutua:** `restore_dbs`, `backup` y `CREATE DATABASE` corriendo en paralelo en múltiples nodos `omlapp_web`, dropeo de bases antes de validar S3/imagen/`podman login`, y doble ejecución en topologías 2-nodos o `upgrade_from_2X`.
4. **Rotación de secretos y detección de cambios rota:** auto-bloqueo en la 2da rotación de Redis ACL, `OML_BUILD_DATE` rompiendo idempotencia en cada corrida, `django.env`/`dialer.env` sin reiniciar workers/addons/dialer, y secretos expuestos en texto plano.
5. **Networking en Podman (`PublishPort` / `prerouting`) vs Firewall/Fail2ban:** filtros Fail2ban incompatibles con formato `journald`, `banaction = nftables` (hook `input`) inefectivo ante DNAT de `PublishPort`, `destroy table` incompatible con Debian 12/Rocky 9, falta de `auto-merge` y subred bridge faltante en `acd`.
6. **Fugas *multi-tenant* / *multi-replica*:** uso de `groups['all']` o `| first` sin intersectar `oml_tenant_hosts`, scrapes Prometheus limitados a 1 réplica por tier y exclusión de `data_stateless` en observabilidad.

### Matriz de Prioridades y Olas de Remediación

| Prioridad | Criterio | Cantidad | Ola / PR sugerido |
| :--- | :--- | :---: | :--- |
| **P0 — Crítico** | Pérdida de datos, caída total tras reboot, bloqueo de rotación/SSH, fallos fatales en deploy/restore, vulnerabilidades activas (secretos expuestos / Fail2ban inoperante) | **25 ítems** | **Ola 1 (PR-1 a PR-4)** — Inmediata |
| **P1 — Alto** | Race conditions de arranque/reconfiguración, ruptura de idempotencia, fallos en cluster/multi-replica/multi-tenant, observabilidad rota | **24 ítems** | **Ola 2 (PR-5 a PR-8)** — Corto plazo |
| **P2 — Medio** | Hardening, compatibilidad de puertos personalizados, roles legacy/no cableados, tooling y limpieza | **18 ítems** | **Ola 3 (PR-9 a PR-10)** — Mantenimiento |

### Flujo de Ciclo de Vida Objetivo (Quadlet + Readiness)

```mermaid
flowchart TD
    A["1. Render .network / .pod / .container / .env"] --> B["2. systemctl daemon-reload incondicional"]
    B --> C{"¿Cambió definición del .pod?"}
    C -- Sí --> D["Detener unidades dependientes + podman pod rm -f systemd-<pod>"]
    D --> E["Iniciar <pod>-pod.service (sin enabled: true)"]
    C -- No --> F["Asegurar <pod>-pod.service started (sin enabled: true)"]
    E --> G["3. Reiniciar servicios cambiados del rol (flush local o tarea determinística)"]
    F --> G
    G --> H["4. Readiness check real (TCP pg_isready / redis-cli ping / HTTP ARI)"]
    H --> I["5. Avanzar al siguiente rol/play sin handlers de datos pendientes"]
```

---

## 2. Prioridad P0 — Críticos (Ola 1)

### PR-1: Integridad de Datos, Backup, Restore y Orquestación de Plays

#### P0.1 (`RC-1`) — `pg_isready` contra socket Unix temporal durante `initdb`
- **Archivo:** [roles/postgresql/tasks/generated.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/postgresql/tasks/generated.yml#L90-L135)
- **Escenario:** *Fresh deploy* (volumen `oml_postgres_data` vacío).
- **Problema:** `podman exec postgresql-server pg_isready -U ... -d ...` omite `-h 127.0.0.1`, respondiendo `rc=0` contra la instancia temporal Unix-only que corre `initdb` antes de `pg_ctl stop` y del arranque TCP real.
- **Solución:**
  ```yaml
  - name: POSTGRESQL Wait until local server accepts TCP connections
    ansible.builtin.command:
      argv:
        - podman
        - exec
        - postgresql-server
        - pg_isready
        - -h
        - "127.0.0.1"
        - -p
        - "{{ postgres_port | default(5432) }}"
        - -U
        - "{{ postgres_username }}"
        - -d
        - "{{ postgres_maintenance_db }}"
    register: postgres_ready
    retries: 60
    delay: 2
    until: postgres_ready.rc == 0
    changed_when: false
  ```
- **Verificación:** *Fresh deploy* con volumen de Postgres nuevo; verificar en logs que `ALTER ROLE` y migraciones no reportan `database system is shutting down` ni `Connection refused`.

#### P0.2 (`RC-5`, `BUG-1`, `BUG-2`, `BUG-54`) — Playbooks de Backup/Restore rotos, race multi-nodo y dropeo prematuro de DB
- **Archivos:**
  - [playbooks/backup.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/playbooks/backup.yml#L3)
  - [playbooks/restore.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/playbooks/restore.yml#L2) y [playbooks/recycle.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/playbooks/recycle.yml#L2)
  - [roles/backup/tasks/restore_dbs.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/backup/tasks/restore_dbs.yml#L2-L46) y [L216-L287](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/backup/tasks/restore_dbs.yml#L216-L287)
  - [roles/backup/tasks/backup_on_demand.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/backup/tasks/backup_on_demand.yml#L2-L35)
- **Escenario:** `./deploy.sh --action=backup`, restore en cluster multi-web, restore con `--tags upgrade_from_2X|restore` o con registry privado.
- **Problemas:**
  1. `playbooks/backup.yml:3` usa `groups.get(...)` en `hosts:` (falla con `'groups' is undefined`).
  2. `restore.yml` y `recycle.yml` importan `../components/...` inexistente.
  3. `restore_dbs.yml` y `backup_on_demand.yml` corren en paralelo en **todos** los hosts `omlapp_web`, corrompiendo DB y pisando el mismo archivo S3.
  4. Tareas L8–L46 de `restore_dbs.yml` (usuario + `backup.env`) carecen de `tags:`, por lo que con `--tags restore|upgrade_from_2X` se dropea la DB en L216 y crashea en L255 al faltar `backup.env`.
  5. Dropea la DB con `force: true` **antes** de hacer `podman login` (si hay registry privado), descargar `BACKUP_RESTORE_IMG`, validar la existencia del dump en S3 y detener los servicios consumidores.
  6. Con `postgres_out: true` en Debian, llama a `pg_isready` sin instalar `postgresql-client` (hang de 180s).
  7. En `backup_on_demand.yml:28-35`, `backup.env` no se actualiza si ya existe (ignora rotación de credenciales).
- **Solución:**
  1. En `playbooks/backup.yml:3`: cambiar a `hosts: "omnileads_aio:omlapp_web"`.
  2. Eliminar o reescribir `playbooks/restore.yml` (importando `site_restore.yml`) y deprecar/remover `playbooks/recycle.yml`.
  3. Elegir **un único host ejecutor por tenant** (`oml_tenant_hosts | intersect(groups['omlapp_web'] | default([]) + groups['omnileads_aio'] | default([])) | unique | first`) y restringir `restore_dbs.yml`, `backup_on_demand.yml` y el cron diario ([os_configuration.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/prerequisitos/tasks/os_configuration.yml#L514)) a `inventory_hostname == oml_db_ops_host`.
  4. Agregar `tags: [install, upgrade, upgrade_from_2X, postgres, restore]` al `block:` raíz de `restore_dbs.yml` (heredándose a L8–L46).
  5. Reordenar `restore_dbs.yml`:
     - Autenticar `podman login` si `container_registry_user` está definido.
     - Hacer `podman pull {{ BACKUP_RESTORE_IMG }}` y verificar existencia/legibilidad del objeto S3 (`head-object` / dry-check) **antes** de `DROP DATABASE`.
     - Detener servicios `omnileads`, `daphne`, workers y `dialer_*` antes del drop si ya existen.
     - Instalar `postgresql-client` (o ejecutar `pg_isready` desde el contenedor `BACKUP_RESTORE_IMG`) cuando `postgres_out: true`.
  6. En `backup_on_demand.yml`: renderizar `backup.env` siempre (idempotente con `template`), sin `when: not backup_env_stat.stat.exists`.
- **Verificación:** Ejecutar `--action=backup` y restore en inventario con 2 `omlapp_web` + registry privado + dump inexistente (debe abortar **sin** dropear la DB).

#### P0.3 (`BUG-15`) — `backup.env` con separadores sin `#`, fuga de secretos en `backup.sh` y bloqueo por `nftables`
- **Archivos:** [roles/prerequisitos/templates/backup.env](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/prerequisitos/templates/backup.env#L1-L20), [roles/prerequisitos/templates/backup.sh](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/prerequisitos/templates/backup.sh#L1-L7)
- **Escenario:** Todos los despliegues (cron de backup diario y `oml_manage`).
- **Solución:**
  1. Comentar líneas 2 y 10 en `backup.env` (`# ---------------------------------------------------------`), usar `TENANT={{ tenant_id | default(tenant_folder | default('omnileads')) }}` y usar `S3_ADDRESSING_STYLE={{ 'path' if (not bucket_out | default(false) | bool) else 'virtual' }}`.
  2. En `backup.sh`: eliminar `set -x` y `source /etc/default/backup.env`, agregar `set -euo pipefail` y pasar `--network=host` (o `--network={{ oml_network }}`) a `podman run` para respetar `@postgres_clients`. Asegurar permisos `0640` en `/var/log/backup_registry.log`.
- **Verificación:** Ejecutar `/opt/omnileads/bin/backup.sh` manualmente con `postgres_nftables: true` y confirmar éxito sin credenciales en `/var/log/backup_registry.log`.

#### P0.4 (`RC-6`, `BUG-3`) — Doble ejecución en topología 2-nodos y doble `cleanup_systemd`/restore en `upgrade_from_2X`
- **Archivos:** [playbooks/site.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/playbooks/site.yml#L5-L28), [playbooks/site_core.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/playbooks/site_core.yml#L24-L58), [playbooks/site_aio_data.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/playbooks/site_aio_data.yml#L34-L61)
- **Escenario:** Inventario 2-nodos (`inventory_example_2.yml`) y migraciones `upgrade_from_2X: true`.
- **Solución:**
  1. Introducir una variable de capa `oml_play_layer` (`all`, `data`, `edge`, `compute`) en `site_core.yml` para que el play `data_statefull:data_stateless` **solo** ejecute prerequisitos, pods de datos, `minio`, `postgresql`, `gearman`, `redis` (nunca `omlapp`/`acd`/`dialer`/`nginx`), y el play `compute` **no** re-ejecute la capa `data` en hosts co-ubicados.
  2. Para `upgrade_from_2X`: crear un archivo marcador idempotente (ej. `/etc/omnileads/.upgraded_from_2x`) tras completar `cleanup_systemd` y `restore_dbs` para impedir re-ejecuciones destructivas, y eliminar la duplicidad entre `site_restore.yml` y `upgrade_from_2X: restore_dbs` (centralizar en un único punto).
- **Verificación:** Dry-run/deploy real sobre `inventory_example_2.yml` y sobre AIO con `upgrade_from_2X: true` + `backup_filename`, verificando que cada capa y el restore corren exactamente **una vez** y en orden `data -> restore -> edge -> compute`.

---

### PR-2: Ciclo de Vida Quadlet / Systemd (`pods`, `dialer`, `websockets`, `prerequisitos`)

#### P0.5 (`BUG-13`) — Eliminar `enabled: true/yes` en todas las unidades generadas por Quadlet
- **Archivos:** `prerequisitos/tasks/main.yml:156-165`, `pods/tasks/main.yml:69,116`, `postgresql`, `redis`, `minio`, `gearman`, `omlapp`, `omlapp_workers`, `acd`, `telephony_edge`, `dialer`, `websockets`, `interaction_processor`, `addons`, `nginx`, `haproxy`, `traefik_lb`, `observability_prometheus`, `observability_promtail`, `backup`, `qa`.
- **Problema:** En systemd ≥ 252 (Debian 12/13, Podman 5), `systemctl enable` sobre unidades generadas por Quadlet falla porque viven en `/run/systemd/generator/`. El arranque al boot lo gestiona el propio generador Quadlet leyendo `[Install] WantedBy=multi-user.target`.
- **Solución:**
  1. Quitar `enabled: true` / `enabled: yes` de **todas** las tareas `ansible.builtin.systemd` que operen sobre `*.service` generados desde `.network`, `.pod` o `.container` en `/etc/containers/systemd/`.
  2. Garantizar que **todos** los templates `.network`, `.pod.j2` y `.container` incluyan explícitamente:
     ```ini
     [Install]
     WantedBy=multi-user.target
     ```
  3. Mantener `enabled: true` únicamente en servicios systemd nativos del SO (`cron`/`crond`, `fail2ban`, `wazuh-agent`, `oml-*-nft.service`).
- **Verificación:** Deploy limpio en Debian 13 (systemd 257 / Podman 5) verificando 0 errores en `omnileads-network.service` (sin caer en `rescue`) y 0 errores de `transient or generated`.

#### P0.6 (`BUG-25`, `BUG-26`) — Dialer `process_*@.container` muertos tras reboot y fallo al escalar réplicas
- **Archivos:**
  - [roles/dialer/templates/process_campaign@.container](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/dialer/templates/process_campaign@.container#L1-L24)
  - [roles/dialer/templates/process_contact@.container](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/dialer/templates/process_contact@.container#L1-L24)
  - [roles/dialer/templates/process_event@.container](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/dialer/templates/process_event@.container#L1-L23)
  - [roles/dialer/tasks/generated.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/dialer/tasks/generated.yml#L219-L241)
- **Solución:**
  1. Agregar `[Install]\nWantedBy=multi-user.target` al final de las 3 plantillas `process_*@.container`.
  2. En `dialer/tasks/generated.yml:232-241`: ejecutar `daemon_reload: true` **de forma incondicional** (sin depender de `dialer_process_worker_replica_runs.changed`, que siempre es `false` en `include_tasks`).
  3. Reemplazar el `state: restarted` incondicional en `L335-L343` (`BUG-33`) para reiniciar solo si cambió `dialer.env`, la plantilla `.container` correspondiente o el symlink de réplica (o usar `state: started` si no hubo cambios).
- **Verificación:**
  - Escalar `dialer_process_campaign_replicas` de `5 -> 7` y luego `7 -> 4` sin tocar otros archivos: debe generar `@6/@7` sin error y limpiar `@5..@7`.
  - Ejecutar `reboot` en el host y comprobar que todos los `dialer-process-*` levantan automáticamente.

#### P0.7 (`BUG-14`, `RC-7`) — Corregir teardown de pods (`systemd-$pod`), reinicio de contenedores hijos y sufijo `.network`
- **Archivos:** [roles/pods/tasks/main.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/pods/tasks/main.yml#L80-L123) y los 9 `.pod.j2` bridgeados en `roles/pods/templates/`.
- **Solución:**
  1. En los 9 templates `.pod.j2` con `Network={{ oml_network }}`: cambiar a `Network={{ oml_network }}.network` para que Quadlet genere `Requires=omnileads-network.service` y `After=omnileads-network.service`.
  2. En `roles/pods/tasks/main.yml:80-97`:
     - Cambiar `podman pod stop "$pod"` / `podman pod rm -f "$pod"` a `"systemd-${pod}"` (y como fallback limpiar `"$pod"` si existiera un pod legacy).
     - Registrar la lista de unidades `stopped_units` (los `.container` detenidos en L86–L92) y, tras levantar `<item>-pod.service`, volver a iniciar esas unidades para no dejar contenedores hermanos apagados en ejecuciones con `--tags pods` o tags de un solo componente.
- **Verificación:** Modificar un `PublishPort` en `data_statefull.pod.j2`, correr `--tags postgres` y confirmar que tanto `postgresql.service` como `minio.service` quedan `active (running)` con el nuevo mapeo de puertos.

#### P0.8 (`RC-4`) — Corregir handler destructivo de `websockets`
- **Archivo:** [roles/websockets/handlers/main.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/websockets/handlers/main.yml#L1-L8)
- **Solución:** Cambiar `name: omlapp_web-pod.service` por `name: websockets.service` y agregar `daemon_reload: true`.
- **Verificación:** Modificar `websockets.env` con `--tags websockets` y verificar que el uptime de `nginx`, `omnileads`, `daphne` y `dialer_api` permanece intacto.

---

### PR-3: Rotación de Secretos, Datos y Propagación de Configuración

#### P0.9 (`BUG-21`, `RC-3`) — Auto-bloqueo en 2da rotación de Redis ACL y colisión con handler de Gearman
- **Archivos:** [roles/redis/tasks/generated.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/redis/tasks/generated.yml#L162-L296), [roles/gearman/handlers/main.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/gearman/handlers/main.yml#L6-L10)
- **Solución:**
  1. En `redis/tasks/generated.yml`:
     - Cuando se inicia una rotación de clave (`not redis_acl_resetpass`, o cuando `redis_password` cambia a vacío `""`), marcar explícitamente `/etc/omnileads/redis_restart_pending` (no filtrar la rotación fuera de la creación del stamp!).
     - Al correr el 2do deploy (cuando `redis_acl_resetpass == true` y todos los clientes ya están en `P2`), ejecutar el reinicio de `redis.service` (con `meta: flush_handlers` + `redis-cli ping`) para que el contenedor recargue `REDISCLI_AUTH=P2` y `redis.conf`, manteniendo coherente el estado para futuras rotaciones `P2 -> P3`.
     - Al desactivar `redis_password` (`P1 -> ""`), disparar reinicio de `redis.service`.
  2. En `gearman/handlers/main.yml`: reiniciar **`gearman.service`** en lugar de `data_stateless-pod.service` (igual que `websockets`), evitando tumbar Redis en medio de una rotación ACL.
- **Verificación:** Probar en lab 3 rotaciones consecutivas (`"" -> P1 -> P2 -> P3 -> ""`) sin intervención manual y verificar `redis-cli` + clientes activos en cada paso.

#### P0.10 (`BUG-22`, `BUG-27`, `BUG-28`, `BUG-29`) — MinIO bucket hardcodeado, corrupción de `omnidialer.sql` y propagación `django.env` / `dialer.env`
- **Archivos:**
  - [roles/minio/tasks/generated.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/minio/tasks/generated.yml#L112) y [L156](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/minio/tasks/generated.yml#L156)
  - [roles/dialer/tasks/generated.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/dialer/tasks/generated.yml#L25-L61) y [L282-L321](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/dialer/tasks/generated.yml#L282-L321)
  - [roles/omlapp_workers/tasks/generated.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/omlapp_workers/tasks/generated.yml#L23-L56) y [L157-L205](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/omlapp_workers/tasks/generated.yml#L157-L205)
  - [roles/addons/tasks/generated.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/addons/tasks/generated.yml#L24-L38)
- **Solución:**
  1. **MinIO:** Reemplazar `MINIO/omnileads` por `MINIO/{{ bucket_name | quote }}` en L112 y L156.
  2. **Dialer SQL:** Eliminar la tarea `dialer/tasks/generated.yml:53-61` y `roles/dialer/templates/omnidialer.sql` (el único dueño de `/etc/omnileads/omnidialer.sql` debe ser el rol `postgresql`).
  3. **`dialer.env`:** Quitar el renderizado duplicado de `dialer.env` desde `omlapp_workers/tasks/generated.yml:38-56` (debe pertenecer exclusivamente al rol `dialer`) o hacer que `dialer` acumule `(dialer_changed_services | default([])) + ...` y también chequee `omlapp_workers_dialer_env_file.changed`.
  4. **`django.env`:** En `omlapp_workers` y `addons`, incluir `(omlapp_env_file.changed | default(false))` como disparador de `*_changed_services` y notificar sus handlers correspondientes (`Restart omlapp_workers services`, `Restart addons services`).
- **Verificación:** En AIO y en nodo workers dedicado, cambiar una variable en `django.env` y otra en `dialer.env`; verificar que `omlapp_workers`, `addons` y los 6 workers singleton de `dialer` se reinicien.

#### P0.11 (`BUG-36`, `BUG-37`, `BUG-38`, `BUG-39`) — Telefonía (`acd`, `telephony_edge`) e `interaction_processor`
- **Archivos:**
  - [roles/acd/templates/acd-app.env](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/acd/templates/acd-app.env#L29)
  - [roles/acd/tasks/nftables.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/acd/tasks/nftables.yml#L46-L109)
  - [roles/telephony_edge/templates/kamailio_webrtc.service](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/telephony_edge/templates/kamailio_webrtc.service#L17)
  - [roles/interaction_processor/templates/callrec_processor.env](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/interaction_processor/templates/callrec_processor.env#L24) y [callrec_transcriber.service](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/interaction_processor/templates/callrec_transcriber.service)
- **Solución:**
  1. `acd-app.env:29`: cambiar a `SIP_PROXY={{ kamailio_pstn_host | default(omni_ip_lan, true) | trim }}:{{ kamailio_pstn_port }}`.
  2. `acd/tasks/nftables.yml`: inspeccionar `podman network inspect {{ oml_network }}` e incluir el CIDR bridge en `acd_nftables_clients` (como hacen los otros 6 roles), y sumar `rtpengine_host` / `kamailio_pstn_host` externos a `acd_nftables_edge_clients`.
  3. `kamailio_webrtc.service:17`: **eliminar inmediatamente** `#{{ dialer_password | default('demoadmin', true)}}`.
  4. `callrec_processor.env:24`: corregir `SUMMARIZE_MODEL:=gemini-1.5-flash` -> `SUMMARIZE_MODEL=gemini-1.5-flash`. En `callrec_transcriber.service`: agregar `Volume=/etc/omnileads/google_credential.json:/app/google_credentials.json:ro` cuando `callrec_transcriptions_engine == 'gcp'` y volumen persistente `Volume=faster_whisper_cache:/opt/models:rw`.

---

### PR-4: Seguridad Crítica (`fail2ban`, `observability`, `upgrade_from_2X`, `cloud_init_scripts`, `certbot`, `qa`)

#### P0.12 (`BUG-42`, `BUG-43`) — Reparar Fail2ban HTTPS (`nginx-https` y `haproxy-https`)
- **Archivos:**
  - [roles/fail2ban/templates/99-omnileads.conf.j2](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/fail2ban/templates/99-omnileads.conf.j2#L34-L58)
  - [roles/fail2ban/templates/nginx-https.conf.j2](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/fail2ban/templates/nginx-https.conf.j2#L8-L12)
  - [roles/fail2ban/templates/haproxy-https.conf.j2](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/fail2ban/templates/haproxy-https.conf.j2#L7-L10)
- **Solución:**
  1. En `nginx-https.conf.j2` y `haproxy-https.conf.j2`: quitar el ancla `^` rígida o agregar `prefregex = ^\S+\[\d+\]:\s+<F-CONTENT>.+</F-CONTENT>$` (y validar con `fail2ban-regex systemd-journal ...`). Eliminar la regla 2 basada en `X-Forwarded-For` en `nginx-https.conf.j2` para cerrar el vector de spoofing.
  2. Para `[nginx-https]` (que corre tras `PublishPort` DNAT de Podman): definir una `banaction` custom de nftables sobre `chain prerouting { type filter hook prerouting priority -150; }` o usar `chain = forward` además de `input` en `nftables.conf`, ya que `input` no ve tráfico DNATeado por netavark.
- **Verificación:** Enviar 25 requests `GET /.env` desde una IP de prueba; verificar que `fail2ban-client status nginx-https` la banea **y** que el request 26 recibe timeout/drop (no 404).

#### P0.13 (`BUG-4`, `BUG-49`, `BUG-50`) — Reparar observabilidad rota en cluster y AIO
- **Archivos:**
  - [roles/topology_normalize/tasks/main.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/topology_normalize/tasks/main.yml#L405-L410)
  - [roles/observability_prometheus/templates/prometheus_gearman.container](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/observability_prometheus/templates/prometheus_gearman.container#L12)
  - [roles/observability_prometheus/templates/prometheus_uwsgi.container](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/observability_prometheus/templates/prometheus_uwsgi.container#L12)
- **Solución:**
  1. Agregar `or oml_runs_data_stateless` a `component_observability_prometheus_enabled`.
  2. En `prometheus_gearman.container:12`: cambiar `--gearmand={{ postgres_host | trim }}:4730` por `--gearmand={{ gearman_host | trim }}:{{ gearman_port }}`.
  3. En `prometheus_uwsgi.container:12`: cambiar `--stats.uri=http://omlapp-uwsgi-server:9191` por `--stats.uri=http://{{ omni_ip_lan | trim }}:9191` (o `http://{{ omlapp_uwsgi_container_name }}:9191` si resuelven en la misma red `omnileads`, verificando allowlist `oml-nginx.nft`).

#### P0.14 (`BUG-55`, `BUG-56`, `BUG-16`, `BUG-30`, `BUG-40`, `BUG-44`) — `upgrade_from_2X`, `cloud_init`, `certbot`, `qa`, `traefik_lb`, `sentiment_analysis`
- **Solución:**
  1. **`upgrade_from_2X`** ([upgrade_to_debian13.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/upgrade_from_2X/tasks/upgrade_to_debian13.yml#L34-L191)):
     - Agregar `failed_when: false` al stop de `unattended-upgrades.service`.
     - En la espera de locks APT (L61–L90): usar `until: apt_lock_wait.rc in [0, 2]` para no dormir 15 min si faltan `fuser`/`lsof` (o usar `flock -n` / `python3 fcntl` nativo).
     - En L160–L191: detectar necesidad de reboot comparando `uname -r` contra el kernel más reciente en `/boot/vmlinuz-*` (o reiniciar siempre tras `dist-upgrade` de Bookworm -> Trixie), no solo `/var/run/reboot-required`.
     - Borrar `/etc/apt/sources.list.d/debian.list` en `upgrade_to_debian13.yml:99-105` para no mezclar repos Bookworm + Trixie.
  2. **`cloud_init_scripts/*`**:
     - En `runcmd`: invocar explícitamente `bash -euo pipefail -c '...'` o escribir scripts POSIX compatibles con `dash` (sin `pipefail`).
     - Limpiar caracteres no-ASCII en `cloud_init_debian13_netinstall.yml`.
     - Eliminar la línea placeholder `REEMPLAZAR` antes del check `[ ! -s ]`, y en `cloud_init_digital_ocean.yml` unir copia + validación + hardening SSH en un único bloque atómico que aborte el hardening si no hay al menos 1 llave válida.
     - Reemplazar el `sed` greedy por `awk` o `grep -Eo '(sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com|ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)) [A-Za-z0-9+/=]+.*'` anclado al inicio de clave.
  3. **`certbot`** ([os_configuration.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/prerequisitos/tasks/os_configuration.yml#L194-L235)): definir `CERTBOT_IMG` en `images.yml`, restringir a hosts `edge` (o `omnileads_aio` sin `edge`), leer siempre `live/{{ fqdn }}/fullchain.pem` y `privkey.pem`, y usar webroot cuando puerto 80 ya esté ocupado.
  4. **`qa`** ([topology_normalize/tasks/main.yml](file:///Users/fpignataro/repos/omldeploytool/ansible/roles/topology_normalize/tasks/main.yml#L438)): restringir `component_qa_enabled: "{{ (qa_env is defined) and (oml_runs_omlapp_web | bool) }}"`, guardar `inicializar_entorno` en el nodo bootstrap único, corregir `TZ={{ TZ }}` en `pstn.env:1` y agregar tag `update`.
  5. **`traefik_lb` y `sentiment_analysis`**: si están deprecados en 3.0, marcarlos explícitamente como deprecados o eliminarlos; si `traefik_lb` sigue vigente, deshabilitar `api.insecure`, montar directorio `/etc/traefik/dynamic` (no archivo único), agregar handlers de reinicio, tags y apuntar a HTTPS `:443`.

---

## 3. Prioridad P1 — Altos (Ola 2)

### PR-5: Determinismo de Handlers, Readiness y Eliminación de Dobles Reinicios

- **P1.1 (`RC-2`, `RC-8`, `RC-10`):**
  - En `postgresql`, `redis` y `gearman`: flushear handlers dentro del propio rol (antes del `wait_for`/`pg_isready`/`redis-cli ping`) para garantizar que el rol entrega el servicio reiniciado y **ready** antes de ceder el control a `site_restore` o a `omlapp`.
  - Eliminar el doble reinicio en `postgresql` (`generated.yml:46` + `67`), `acd` (`generated.yml:190` + handler), `telephony_edge` (`generated.yml:108` + handler), `nginx` (`generated.yml:39` + handler) y `observability_prometheus` (`main.yml:217` + handler): o bien se reinicia inline (sin `notify`), o bien se usa `notify` + `meta: flush_handlers` al punto exacto del rol.
  - Agregar espera de `redis_host:redis_port` y `acd_host:acd_ari_port` (cuando aplique) en `omlapp/tasks/generated.yml` antes de `django_runtime_bootstrap.sh`, y agregar `After=rtpengine.service` a `kamailio_*.service` y `After=acd-server.service` a `acd-app.service`.
  - En `redis/tasks/generated.yml:328`: quitar el `when: redis_password | length > 0` de la tarea `REDIS Wait until local server accepts connections` para que siempre valide `PONG`.
  - En `restore_dbs.yml:122-137`: reemplazar `wait_for` TCP por `pg_isready -h 127.0.0.1` en el nodo `data_statefull` del tenant actual.

### PR-6: Idempotencia, Variables de Entorno y Multi-Tenant

- **P1.2 (`BUG-31`):** Eliminar `OML_BUILD_DATE` variable minuto-a-minuto de `django.env` (usar `omnileads_release` o fecha del commit de git) para que `/etc/default/django.env` sea idempotente y no reinicie `omnileads`/`daphne`/`omlapp_workers` ni ejecute `cambiar_admin_password` en cada corrida.
- **P1.3 (`BUG-32`):** Corregir `GOOGLE_MAPS_CENTER`:
  - En `django.env:66`: renderizar `GOOGLE_MAPS_CENTER={{ google_maps_center }}` (sin `${...}`).
  - En `django.service`, `omlapp_workers/*.container` y `addons/*.container`: eliminar la duplicación `Environment=GOOGLE_MAPS_CENTER=...` (o envolverlo en comillas simples `Environment='GOOGLE_MAPS_CENTER={{ google_maps_center }}'` para que systemd no parta el JSON en espacios).
- **P1.4 (`BUG-5`, `BUG-6`, `BUG-7`, `BUG-8`, `BUG-9`, `BUG-10`):**
  - Resolver conflicto `images.yml` vs `images_release.yml`: mover `images_release.yml` fuera de `group_vars/all/` (por ejemplo a `releases/` o cargarlo explícitamente por variable) para que Ansible no lo auto-cargue en paralelo.
  - Agregar `{%-`/`-%}` en `postgres_host`, `redis_host` y `gearman_host` en `topology_normalize/tasks/main.yml:145-184`.
  - Proteger `hostvars[item].get('ansible_host', item)` en `topology_normalize/tasks/main.yml:9-18`.
  - Agregar `MINIO_IMG` al loop de `oml_container_registry` (`topology_normalize:357-373`).
  - Cambiar `component_observability_promtail_enabled` a `(loki_url | default('') | string | trim | length) > 0 or (oml_observability_deploy | default(false) | bool)`.
  - Intersectar **todos** los cálculos de peers con `oml_tenant_hosts`: `oml_layout`, `omlapp_db_bootstrap_host`, `dialer_db_index_host`, `omlapp_web.pod.j2`, delegación en `restore_dbs.yml:74`, `haproxy_tenant_group` (`haproxy/tasks/generated.yml:13-33`) y las allowlists `nftables`.
- **P1.5 (`BUG-33`, `BUG-34`, `BUG-41`):**
  - En `dialer.env:37`: cambiar `WEBSOCKET_SERVER="wss://{{ fqdn }}/channels/omnidialer"` y `:{{ gearman_port }}`, y usar `dialer_log_level | int`.
  - Limpiar `enterprise.pod` y sus 4 contenedores cuando `component_addons_enabled` pasa de `true` a `false`.
  - Corregir en `rtpengine.env`: `rtpengine_log_level` y `rtpengine_ctl_port`; en `kamailio_*.env`: usar `(homer_host | default('') | trim | length) > 0` y `itsp_nodes | default('')`; en `acd-server.env`: `acd_log_level`; en `acd-app.env`: agregar `GEARMAN_JOB_SERVERS`; en `callrec_processor.env`: agregar `REDIS_USERNAME` y `REDIS_PASSWORD` y proteger `GEMINI_API_KEY` con `default('')`.

### PR-7: Hardening y Portabilidad de `nftables`, HAProxy, MinIO y Wazuh

- **P1.6 (`RC-9`, `BUG-45`):** Unificar los 7 roles con `nftables` (`postgresql`, `redis`, `minio`, `gearman`, `acd`, `nginx`, `observability_prometheus`):
  1. Reemplazar `destroy table inet oml_<svc>` por el idioma portable (compatible con Debian 12 `nftables 1.0.6` y Rocky 9):
     ```nft
     table inet oml_<svc> {}
     delete table inet oml_<svc>
     table inet oml_<svc> {
       set ... {
         type ipv4_addr
         flags interval
         auto-merge
         elements = { ... }
       }
     }
     ```
  2. Agregar `auto-merge;` a todos los sets `flags interval`.
  3. Incluir `127.0.0.0/8` en las cadenas `prerouting` y fallar explícitamente si `podman network inspect {{ oml_network }}` no devuelve subred (no dejar `_bridge: []` en silencio).
  4. En `nginx/tasks/nftables.yml:160`: validar `_edge | length > 0` directamente (antes de concatenar `127.0.0.1/8`).
  5. En `oml-*-nft.service.j2`: usar `ExecReload=/usr/sbin/nft -f /etc/omnileads/oml-<svc>.nft` y ejecutar `state: reloaded` (o solo `nft -f` atómico sin `systemctl restart`) para eliminar la ventana *fail-open* de `ExecStop`.
- **P1.7 (`BUG-46`, `BUG-23`, `BUG-47`):**
  - **HAProxy:** Agregar `timeout tunnel 3600s` en `backend nginx_cluster`, agregar `check-sni str(...)` en servidores backend y validar con `haproxy -c -f` antes de instalar `haproxy.cfg`.
  - **MinIO:** Agregar `--console-address :9001` en `minio.service:14`, añadir `no_log: true` a tareas `mc`, quitar `|| true` silenciosos (chequear existencia o `mb --ignore-existing`), agregar tag `update` a tareas de start/bootstrap, actualizar clave en `admin user add` cuando cambia `bucket_secret_key` y corregir URL duplicada en `minio/defaults/main.yml`.
  - **Wazuh:** Actualizar `<address>{{ wazuh_manager }}</address>` en `/var/ossec/etc/ossec.conf` antes de reiniciar tras `agent-auth`, y separar la condición de desinstalación (`wazuh_agent_package_state == 'absent'`).

### PR-8: Observabilidad Multi-Replica, Promtail y `prerequisitos`

- **P1.8 (`BUG-51`, `BUG-52`):**
  - **Prometheus:** Iterar todos los peers del tenant en `omlapp_web`, `acd` y `edge` dentro de `prometheus.yml` y `validate_scrape.yml` (en lugar de variables escalares).
  - **Promtail:** Quitar `-config.expand-env=true` (o pasar credenciales vía env file sin expandir YAML), entrecomillar `username`/`password` con `| to_json`, bajar permisos de `promtail.yml` a `0640` sin `backup: true`, agregar `matches: _SYSTEMD_UNIT=dialer_process_<tipo>@*.service` (o un único job con regex), montar también `/var/log/journal` si existe, agregar `acd-channel-audit.service` y `audiosocket.service`, y pasar Basic Auth al healthcheck `uri`.
- **P1.9 (`BUG-17`, `BUG-18`, `BUG-19`):**
  - En `os_configuration.yml`: cambiar modo de `/etc/omnileads` de `0764` a `0755`, agregar tags `[install, upgrade, update]` (y parciales) a creación de usuario/directorio, limpiar tareas muertas `L371-L399` y detener también `nginx.service` antes de recrear `django_static` únicamente en `oml_runs_omlapp_web`.
  - En `oml_manage.sh`: agregar `--network=host` y usar `${REDIS_IMG}` en `redis_cli_launch`, filtrar exactamente `^REDIS_HOSTNAME=` en `grep`, sanear `--`/`N/A` en `awk` con `trap` de limpieza de `mktemp`, evitar chequeo de contenedores locales de datos en nodos `omlapp_web` remotos, y unificar resolución de alias/`KNOWN_PODS` (agregando `enterprise` y `qa`) en `start`/`stop`.

---

## 4. Prioridad P2 — Medios y Tooling (Ola 3)

### PR-9: Consistencia de Puertos, Tags, `daemon_reload` y `force_image_pull`

- **P2.1 (`BUG-20`, `BUG-24`, `BUG-35`, `BUG-48`, `BUG-53`):**
  - Parametrizar puertos en `data_statefull.pod.j2` (`postgres_port`, `9000`, `9001`, condicionados a `not postgres_out` / `not bucket_out`), `data_stateless.pod.j2` (`redis_port`, `gearman_port`), `postgres.conf`, `redis.conf`, `gearman.service`, `websockets.env` (`websocket_port`, `redis_port`), `django.env` (`kamailio_wss_port`).
  - Reemplazar todos los `when: <loop_var> is changed` de `daemon_reload` por `daemon_reload: true` incondicional en `omlapp_workers`, `acd`, `telephony_edge`, `addons`, y agregar `daemon_reload: true` en handlers de `omlapp_workers`, `dialer`, `interaction_processor`, `addons`, `nginx`, `observability_prometheus` y `observability_promtail`.
  - Agregar `tags: [update]` faltantes en tareas `state: started` de `omlapp_workers`, `interaction_processor`, `addons` y en `assert` de réplicas en `dialer`.
  - Hacer que `podman pull` bajo `force_image_pull: true` compare digest previo vs nuevo y notifique reinicio del servicio en `postgresql`, `redis`, `minio`, `gearman` y `websockets`.
  - `redis.conf`: permisos `0640` + `no_log: true`; `omnidialer.sql` (en `postgresql`): entrecomillar `OWNER TO "{{ postgres_username }}"`; `acd/tasks/generated.yml:100`: `follow: true` en `stat` de `cert.pem`; `fail2ban`: usar `ansible_port | default(ansible_ssh_port | default(22))` y limpiar prefijo `sip:` en `itsp_nodes`; unificar `PROMETHEUS_PODMAN_EXPORTER_IMG` y eliminar `:latest`; limpiar `asterisk_retrieve_conf.service` y `DNS=8.8.8.8` en `call_logger.container`.

### PR-10: Playbooks Auxiliares, Devenv y Scripts de Operación

- **P2.2 (`BUG-11`, `BUG-12`, `BUG-57`):**
  - Agregar `tags: [always]` a las aserciones de `playbooks/aio.yml` y `playbooks/cluster.yml`.
  - En `deploy.sh:384-387`: mover `--extra-vars "oml_observability_deploy=true"` **después** de `"${common_extra_vars[@]}"`, y manejar entornos sin `.git` en `release_value()`.
  - Corregir `inventory_example_4.yml` (nombres `tenant_example_4_*` consistentes).
  - En `roles/devenv_images/tasks/main.yml:26-34`: incluir `'all' in ansible_run_tags` y cablear el rol donde corresponda; en `prerequisitos/tasks/main.yml`: respetar `not (oml_devenv | default(false) | bool)` en `apt`/`dnf` y extender `prerequisitos_partial_deploy_tags` + Rocky/Alma package install a `upgrade`/`update`/parciales.
  - En `Makefile`: apuntar `INVENTORY` a `inventory_example_1.yml` y `collections` a `requirements.yml`.
  - En `bootstrap.sh`: agregar `cd "$(dirname "$0")"`.
  - En `ci/patch_vault_cicd.sh`: escribir salida cifrada a archivo temporal y hacer `mv` atómico sobre `$vault_file`, y reemplazar `sed -i` por Python/YAML parser o `awk` portable con escape seguro.

---

## 5. Checklist de Verificación Post-Remediación

Antes de dar por cerrada cada ola, validar los siguientes escenarios en entorno de prueba (Debian 13 / Podman 5):

- [ ] **Fresh Deploy AIO** (`inventory_example_1.yml`, `bucket_name` personalizado, `redis_password` activo, `postgres_nftables`/`acd_nftables`/`nginx_nftables: true`, `fail2ban: true`).
- [ ] **Fresh Deploy 2-Nodos** (`inventory_example_2.yml` con `backup_filename`): verificar ejecución única por capa y orden `data -> restore -> edge -> compute`.
- [ ] **Fresh Deploy Cluster Multi-Réplica** (`inventory_example_5.yml`: 2 `omlapp_web`, 2 `acd`, `data_stateless` dedicado): verificar scrapes Prometheus en **todas** las réplicas y en `data_stateless` (`redis`, `gearman`, `uwsgi`, `acd`, `haproxy`).
- [ ] **Idempotencia (`--action=update`)**: segunda corrida consecutiva debe reportar `changed=0` en `omlapp`, `omlapp_workers`, `dialer` (incluidas réplicas `@N`), `postgresql`, `redis` y `minio`, sin reiniciar ningún contenedor.
- [ ] **Reboot Test**: reiniciar todos los nodos y confirmar 100% de pods y contenedores levantados, incluidos `dialer_process_*@N.service` y `omnileads-network.service`.
- [ ] **Rotación de Credenciales**: rotar `redis_password` 3 veces seguidas (`P1 -> P2 -> P3`), `postgres_password` y `bucket_secret_key`; verificar que todos los workers (`omlapp_workers`, `addons`, `dialer`, `acd`, `telephony_edge`) toman los nuevos secretos sin lockout.
- [ ] **Escalado Dinámico**: cambiar `dialer_process_campaign_replicas` (`5 -> 7 -> 3`) con `--action=dialer` sin tocar otros archivos.
- [ ] **Seguridad Activa**: probar bloqueo real en `[nginx-https]` y `[haproxy-https]` con probes `/.env`, verificar `nft -c -f` en Debian 12 y Debian 13 con CIDRs solapados en `*_nftables_extra_src`, y confirmar ausencia de secretos en `/etc/containers/systemd/*` y `/var/log/backup_registry.log`.
- [ ] **Backup & Restore**: ejecutar `./deploy.sh --action=backup` y restore con dump válido y con dump inexistente (debe abortar antes de `DROP DATABASE`).
