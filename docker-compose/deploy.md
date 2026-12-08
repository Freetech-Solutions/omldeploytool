# Documentación del stack de despliegue

Este documento describe la función de cada servicio del stack de OMniLeads desplegado con Docker Compose y cómo adaptar el despliegue a distintos escenarios mediante el archivo `.env`.

El modelo es de **stack único**: la plantilla `docker-compose-template.yml` define **todos** los componentes — **OMniLeads** (contact center) + **OMniDialer** + telefonía (SIP, WebRTC, ACD) + herramientas de QA/desarrollo. Ya no existen los entornos `test-env` / `dev-env` / `prod-env`: el mismo stack funciona para **desarrollo**, **producción**, con **edge server externo** o con **data server externo**, según los valores que se configuren en el `.env`.

## Descarga y despliegue con curl

No hace falta clonar el repositorio a mano: `deploy.sh` se descarga directamente y se encarga de todo — clona/actualiza `omldeploytool` en la rama indicada, inicializa los submódulos, genera `docker-compose.yml` y `.env` desde las plantillas y construye las imágenes.


```bash
# Elegir la rama a desplegar
RAMA=develop-3.0
curl -fsSL "https://gitlab.com/omnileads/omldeploytool/-/raw/${RAMA}/docker-compose/docker_install_linux.sh" -o docker_install_linux.sh
bash docker_install_linux.sh
```

```bash
# Elegir la rama a desplegar
RAMA=develop-3.0
curl -fsSL "https://gitlab.com/omnileads/omldeploytool/-/raw/${RAMA}/docker-compose/deploy.sh" -o deploy.sh
bash deploy.sh "$RAMA"
```

Si GitLab no está disponible, se puede usar el mirror de GitHub:

```bash
curl -fsSL "https://raw.githubusercontent.com/Freetech-Solutions/omldeploytool/${RAMA}/docker-compose/deploy.sh" -o deploy.sh
chmod +x deploy.sh
./deploy.sh --repo=github.com/Freetech-Solutions "$RAMA"
```

Al finalizar, el stack queda listo en `./omldeploytool/docker-compose/`:

```bash
cd omldeploytool/docker-compose
./oml_manage.sh up -d bootstrap   # solo el primer deploy
```

En los arranques siguientes:

```bash
./oml_manage.sh up -d
./oml_manage.sh down
```

> Requiere que `deploy.sh` esté pusheado en la rama elegida. Opciones útiles: `./deploy.sh --no-build` (sin build de imágenes), `--path=/srv/` (directorio destino del clone). Ver `./deploy.sh --help`.

## Archivos involucrados

| Archivo | Rol |
|---------|-----|
| `docker-compose-template.yml` | Plantilla versionada con todos los componentes. |
| `docker-compose.yml` | Copia de trabajo que usa Compose (gitignored). |
| `env` | Plantilla de variables con todos los valores y comentarios. |
| `.env` | Copia de trabajo de variables (gitignored). |

## Inicio rápido

```bash
cd docker-compose
cp docker-compose-template.yml docker-compose.yml
cp env .env
# editar .env según el escenario (ver "Modos de despliegue")

# Solo el primer deploy
./oml_manage.sh up -d bootstrap

# Arranques siguientes
./oml_manage.sh up -d
./oml_manage.sh down
```

> **Primer deploy:** `./oml_manage.sh up -d bootstrap` corre una sola vez las migraciones, `django_commands.sh`, `django_runtime_bootstrap.sh` (`collectstatic`, permisos, `regenerar_asterisk`) y deja la clave de `admin` en `admin`. Ese trabajo vive en el servicio one-shot `django-commands` (profile `django-commands`); `omlapp` arranca con `DJANGO_ENTRYPOINT` y no lo repite.
>
> **Después del primer deploy:** `./oml_manage.sh up -d` levanta el stack y `./oml_manage.sh down` lo baja. `bootstrap` no forma parte del arranque habitual.
>
> Tras cambiar `APP_IMG` o las plantillas de estáticos/telefonía, con el stack ya creado: `./oml_manage.sh django-runtime-bootstrap`. Si también hacen falta los comandos iniciales de datos: `./oml_manage.sh django-commands`. Datos de demo: `./oml_manage.sh data-generate`. Para volver a dejar `admin` / `admin`: `./oml_manage.sh reset-pass`.

---

## Backend

Servicios de datos e infraestructura compartida: bases de datos, caché, almacenamiento de objetos y cola de trabajos.

| Servicio | Función |
|----------|---------|
| **postgresql** | Instancia única de PostgreSQL (puerto 5432). Contiene la DB `omnileads` (OML) y la DB `omnidialer` (dialer), creada al init con `omnidialer.sql` — el mismo patrón que el rol Ansible `postgresql`. |
| **redis** | Cache, sesiones, pub/sub y colas en tiempo real. Usado por la web, los workers, los websockets y el ACD. |
| **minio** | Almacenamiento de objetos compatible con S3 para grabaciones y archivos media. API interna en el puerto `9000` y consola en `9001` (sin publicación al host). Límites de recursos: `1G` / `0.5 CPU`. |
| **createbuckets** | Tarea one-shot (`restart: "no"`) que, al levantar el stack, crea el bucket `omnileads`, el usuario `omlminio` y asigna la política `readwrite`. |
| **gearman** | Cola de trabajos distribuidos. La usan el ACD (registro de llamadas), el dialer (campañas/contactos/eventos) y los procesos post-llamada. |

---

## Tel-ACD (Asterisk / ACD)

Componentes del *Automatic Call Distribution*: Asterisk como PBX/ACD, generación de configuración, FastAGI y aplicación ARI.

| Servicio | Función |
|----------|---------|
| **fastagi** | Servicio FastAGI consultado por Asterisk para variables de canal desde Redis (`omni-retrieve-conf`) y persistencia de encuestas (`omni-survey-answer`). Conecta con PostgreSQL y Redis. |
| **acd-conf-generator** | Genera la configuración de Asterisk (`astconf.py`) a partir de los datos de OMniLeads y la escribe en el volumen compartido `asterisk_conf`. |
| **acd-server** | Asterisk como PBX/ACD. Gestiona llamadas, colas y grabaciones (volúmenes `asterisk_callrec`, `asterisk_conf`, `asterisk_sounds`). Recibe una IP fija (`ACD_HOST_IP`) dentro de la red `omnileads`. |
| **acd-app** | Aplicación ARI (Asterisk REST Interface) que orquesta llamadas en Asterisk vía Stasis: transferencias, grabación, integración con el dialer y con la API REST de OMniLeads. El volumen de código `${REPO_PATH}/acd/source/ari-app/` está comentado: corre la imagen `ACD_IMG`. |
| **audiosocket** | Servidor AudioSocket en el puerto `9092` para voicebots (`VOICEBOT_VENDOR`, por defecto `ces`). Lee la sesión en Redis y hace el handoff HTTP hacia `omlapp` (`OML_API_BASE_URL`, `VOICEBOT_USERNAME` / `VOICEBOT_PASSWORD`). `acd-app` lo alcanza por `AUDIOSOCKET_ADDR` (por defecto `audiosocket:9092`). El montaje de credenciales GCP está comentado. |
| **acd-channel-audit** | Publica en Redis DB 3 la foto de canales dialer PSTN del Asterisk local (`OML:ACD:{node}:CHANNELS` / `RINGING` + heartbeat). Sin Gearman ni dependencia del dialer; no escribe `OML:CALLS:{camp}:DIALER`. |

---

## Tel-bridges (puentes SIP/RTP)

Proxy SIP para PSTN y media proxy RTP. Usan la red bridge `omnileads` con IPs estáticas (Kamailio dispatcher/allowlist y PJSIP identify matchean por IP origen, no por DNS). Si se usa un **edge server externo**, estos contenedores locales dejan de ser necesarios (ver *Modos de despliegue*).

| Servicio | Función |
|----------|---------|
| **kamailio-pstn** | Proxy SIP para tráfico PSTN. Enruta llamadas entrantes/salientes hacia el ACD y se apoya en `rtpengine` para el media. Usa la trunk hacia los ITSPs definidos en `KAMAILIO_ITSP_NODES`. IP fija `KAMAILIO_PSTN_IP`. |
| **rtpengine** | Media proxy RTP/SRTP. Intermedia el tráfico de audio/video entre WebRTC (SRTP) y RTP clásico (Asterisk, troncales). Rango de puertos `RTPENGINE_RTP_PORT_MIN` – `RTPENGINE_RTP_PORT_MAX`. |

---

## Web-services

Servidor web, aplicación Django (uWSGI/ASGI), WebSockets y proxy SIP WebRTC. Punto de entrada HTTP/HTTPS y de conexiones en tiempo real.

| Servicio | Función |
|----------|---------|
| **omlapp** | Aplicación web principal (uWSGI), imagen `APP_IMG`. Expone la UI y las APIs REST de OMniLeads. Healthcheck contra `:8099/`. El proceso lo define `DJANGO_ENTRYPOINT` (en `env`, `/opt/omnileads/bin/init_uwsgi.sh`). Espera `postgresql`, `redis`, `minio` y `acd-server` healthy. El montaje de `${REPO_PATH}/django/` está comentado en la plantilla. |
| **daphne** | Servidor ASGI (`init_daphne.sh`, puerto `DAPHNE_PORT`, por defecto `8098`) para peticiones asíncronas y WebSockets de Django Channels. |
| **websockets** | Servidor WebSocket dedicado (`0.0.0.0:8000`) para presencia, notificaciones y actualizaciones en vivo. Depende de `redis`. |
| **nginx** | Reverse proxy HTTPS publicado en el host (`443:443`). Sirve estáticos, reparte tráfico a `omlapp` (WSGI), `daphne` (ASGI), `websockets` y `kamailio-webrtc`. Arranca cuando `omlapp` está healthy y `daphne` / `websockets` ya iniciaron. El modo de la SPA lo define `NGINX_WEBUI_MODE` (en `env`, `static`). Sirve la SPA core en `/webui-app/` (`NGINX_WEBUI_APP_PATH`, post-`collectstatic`; iframes de `/webui/app/...` como email). El montaje de `.custom_conf/certs/` está comentado en la plantilla. |
| **kamailio-webrtc** | Proxy SIP para clientes WebRTC: registro de extensiones, autenticación efímera (`AUTHEPH_SK`) y enrutamiento hacia Asterisk. |

---

## Workers (Django + ACD)

Workers que ejecutan tareas en segundo plano, listeners de eventos y schedulers contra Django y el ACD.

| Servicio | Función |
|----------|---------|
| **msgs-orchestrator** | Orquestador de canales digitales (WhatsApp, Facebook, Instagram). Escala con `MSGS_ORCHESTRATOR_REPLICAS`. |
| **email-fetch** | Canalidad email: IMAP inbound (`run-email-fetch-service`). Una sola réplica. |
| **background-tasks** | Tareas en segundo plano (Channels). Escala con `BACKGROUND_TASKS_REPLICAS`. |
| **supervision-events-listener** | Consumer group Streams de supervisión. Escala con `SUPERVISION_EVENTS_LISTENER_REPLICAS`. |
| **presence-heartbeat-scheduler** | Scheduler de heartbeats de presencia (dejar en 1; usa `run_once`). |
| **daily-redis-cleanup** | Limpieza diaria de Redis (dejar en 1; usa `run_once`). |
| **background-dialer-tasks** | `omnidialer_events_listener`. Escala con `OMNIDIALER_EVENTS_LISTENER_REPLICAS`. |
| **dashboard-agent-scheduler** | Actualización programada del reporte del día actual por agente. |
| **supervision-agentes-scheduler** | Actualización programada de los reportes de supervisores. |
| **concurrency-scheduler** | Solo Enterprise (profile `enterprise`, `COMPOSE_PROFILES=enterprise` en `.env`). Sincroniza cada hora el máximo de agentes concurrentes con el Register Server (dejar en 1; usa `run_once`). Ejecución manual: `python manage.py sincronizar_concurrencia_agentes`. |
| **call-logger** | Worker Gearman que recibe los eventos de llamadas emitidos por el ACD y los persiste en PostgreSQL (duración, disposición, etc.). |

---

## Dialer-stack

Pila del OMniDialer: API y workers Gearman que procesan campañas, contactos y eventos. La base `omnidialer` vive en el mismo servicio `postgresql` (no hay instancia aparte). Los nombres y agrupación de workers son simétricos a los Quadlets de Ansible (`ansible/roles/dialer/templates/`).

| Servicio | Función |
|----------|---------|
| **dialer-api** | API HTTP del dialer (puerto interno 1440). Recibe órdenes desde Django para crear, pausar, reanudar o detener campañas y gestionar contactos. |
| **dialer-process-contact** | Worker Gearman: procesamiento de contactos (marcado, resultado, reagenda). Escala con `DIALER_PROCESS_CONTACT_REPLICAS`. |
| **dialer-process-camp** | Worker Gearman: procesamiento de campañas (estado, progreso). Escala con `DIALER_PROCESS_CAMPAIGN_REPLICAS`. |
| **dialer-process-event** | Worker Gearman: procesamiento de eventos del dialer. Escala con `DIALER_PROCESS_EVENT_REPLICAS`. |
| **dialer-scheduler** | Worker Gearman `schedule-agenda`. Escala con `DIALER_SCHEDULER_REPLICAS` (por defecto `1`). |
| **dialer-channel-audit** | Worker Gearman `audit-active-channels`: suma fotos Redis de `acd-channel-audit` (`OML:ACD:*`) y corrige `OML:CALLS` con histéresis asimétrica (no Gearman sync a Asterisk). Una sola instancia (sin `replicas`). |
| **dialer-manage-campaign** | Worker Gearman: ciclo de vida de campañas (`create/start/pause/resume/stop/edit/delete-campaign`, `change-database`). |
| **dialer-send-reports** | Worker Gearman: envío de reportes del dialer. |
| **dialer-incidence-rules** | Worker Gearman: reglas de incidencia (`add/create/update/delete`). |
| **dialer-render-template** | Worker Gearman `render-template`. |
| **dialer-metrics** | Exporta métricas Prometheus del dialer (`omnidialer_metrics.py`) en el puerto `7099`, publicado al host como `DIALER_METRICS_HOST_PORT` (por defecto `7099`). Lee Redis DB 3. Una réplica. |

---

## Processing-services (post-llamada)

Procesamiento de las grabaciones generadas por Asterisk: compresión y subida a S3/MinIO y transcripción/summarization opcional.

| Servicio | Función |
|----------|---------|
| **callrec-compressor** | Comprime las grabaciones que llegan al volumen `asterisk_callrec` y las publica en el bucket S3/MinIO. |
| **callrec-transcriber** | Transcripción y/o resumen de grabaciones. Soporta varios motores STT (`STT_ENGINE`: `openai`, `gemini`, `gcp`, `local`/faster-whisper) y summarization con Gemini (`SUMMARIZE_ENGINE`, `SUMMARIZE_MODEL`, `SUMMARIZE_ENABLED`, `GEMINI_API_KEY`). Cachea modelos locales en el volumen `faster_whisper_cache`. |

---

## Herramientas QA y de desarrollo

`pbxemulator`, `redisinsight` y `pgadmin` forman parte del stack que levanta `up`. `django-commands` solo corre con el profile `django-commands` (`up -d bootstrap`, `django-commands` o `django-runtime-bootstrap`).

En la plantilla están comentados y no arrancan: `vue-cli`, `vue-build`, `nginxcgi` y `voice-ai`. Para usarlos hay que descomentar el servicio en la copia de trabajo `docker-compose.yml`.

| Servicio | Función |
|----------|---------|
| **django-commands** | Contenedor one-shot (profile `django-commands`, `restart: "no"`). El comando de la plantilla es `django_commands.sh` y después `django_runtime_bootstrap.sh` (`collectstatic`, permisos, `regenerar_asterisk`). `./oml_manage.sh up -d bootstrap` lo ejecuta una vez, en el primer deploy, y además corre migraciones y `cambiar_admin_password`. Requiere `postgresql`, `redis`, `minio`, `gearman` y `acd-server` healthy. |
| **pbxemulator** | Emulador PSTN para QA. Simula escenarios de llamadas salientes/entrantes según `PSTN_EMULATOR_MODE` (ver comentarios en `.env`). Publica `4569/udp` y usa la IP fija `PSTN_EMULATOR_IP`. El dialplan custom está comentado. |
| **redisinsight** | Interfaz web para inspeccionar Redis. Publicado en `127.0.0.1:7963 → 5540`. |
| **pgadmin** | Interfaz web para administrar PostgreSQL (bases `omnileads` y `omnidialer` en el mismo servidor). Publicado en `127.0.0.1:5050 → 80`. Credenciales: `PGADMIN_DEFAULT_EMAIL` / `PGADMIN_DEFAULT_PASSWORD` (`admin@omnileads.com` / `admin`). Espera a que `postgresql` esté healthy. |

---

## Modos de despliegue (vía `.env`)

El mismo `docker-compose.yml` cubre todos los escenarios; lo único que cambia es el `.env`.

La plantilla y el archivo `env` salen en modo producción: `DJANGO_SETTINGS_MODULE=ominicontacto.settings.production`, `DJANGO_ENTRYPOINT=/opt/omnileads/bin/init_uwsgi.sh` y `NGINX_WEBUI_MODE=static`. El código de Django, los certificados y las herramientas Vue quedan comentados.

### Desarrollo

En `.env`:

```bash
DJANGO_SETTINGS_MODULE=ominicontacto.settings.develop
DJANGO_ENTRYPOINT=/opt/omnileads/bin/init_devenv.sh
NGINX_WEBUI_MODE=rproxy
```

En la copia de trabajo `docker-compose.yml`, descomentar el volumen de `omlapp`:

```yaml
- ${REPO_PATH}/django/:/opt/omnileads/ominicontacto/
```

Con ese montaje, los cambios de Django se ven sin rebuild. `pbxemulator`, `redisinsight` y `pgadmin` ya forman parte del `up`. `vue-cli` y `vue-build` siguen comentados: hay que descomentarlos para el dev server de Vue (`localhost:8081`) y para que `NGINX_WEBUI_MODE=rproxy` tenga a quién proxyar la SPA.

### Producción

```bash
DJANGO_SETTINGS_MODULE=ominicontacto.settings.production
DJANGO_ENTRYPOINT=/opt/omnileads/bin/init_uwsgi.sh
NGINX_WEBUI_MODE=static
OML_HOSTNAME=<IP o FQDN del host>
PUBLIC_IP=${OML_HOSTNAME}
FQDN=midominio.com
DJANGO_ALLOWED_HOSTS=${FQDN},${OML_HOSTNAME}
DJANGO_CSRF_TRUSTED_ORIGINS=https://${FQDN}
```

- Para certificados propios, descomentar en `nginx` el volumen `.custom_conf/certs/:/etc/omnileads/certs:ro` y dejar los archivos en `.custom_conf/certs/`.
- Revisar y cambiar todos los secretos del `.env` (passwords de Postgres, AMI, dialer, `DJANGO_SECRET_KEY`, etc.).
- Detrás de NAT: `RTPENGINE_NAT=true` y `PUBLIC_IP` con la IP pública.
- En producción se puede levantar una lista explícita de servicios y dejar afuera `pbxemulator`, `redisinsight` y `pgadmin`.

### Edge server externo

Cuando el plano de borde (SIP WebRTC/PSTN + media) corre en otro host:

```bash
KAMAILIO_WEBRTC_HOSTNAME=<IP o FQDN del edge>
KAMAILIO_PSTN_HOSTNAME=<IP o FQDN del edge>
RTPENGINE_HOSTNAME=<IP o FQDN del edge>
```

El resto del stack resuelve la señalización y el media contra ese edge externo; los contenedores locales `kamailio-webrtc`, `kamailio-pstn` y `rtpengine` dejan de ser necesarios.

### Data server externo

Cuando las bases de datos, caché, cola y object storage corren en otro host:

```bash
POSTGRES_HOSTNAME=<IP o FQDN>     # + POSTGRES_HA / POSTGRES_NODE_RO / POSTGRES_SSL si aplica
REDIS_HOSTNAME=<IP o FQDN>
GEARMAN_HOSTNAME=<IP o FQDN>
BUCKET_NAME=<bucket>
BUCKET_ACCESS_KEY_ID=<access key>
BUCKET_SECRET_ACCESS_KEY=<secret>
BUCKET_ENDPOINT=https://<endpoint S3 público>
BUCKET_ENDPOINT_INTERNAL=http://<endpoint S3 interno>
```

- `DIALER_POSTGRES_SERVER` sigue a `POSTGRES_HOSTNAME` (misma instancia): la DB `omnidialer` debe existir en el servidor externo — el script `omnidialer.sql` sólo corre automáticamente en el init del postgres embebido, así que en un Postgres externo hay que aplicarlo a mano.
- Los contenedores locales `postgresql`, `redis`, `gearman`, `minio` y `createbuckets` dejan de ser necesarios.

---

## Diagrama de dependencias (alto nivel)

```mermaid
flowchart TB
  subgraph backend [Backend]
    postgresql[postgresql]
    redis[redis]
    minio[minio]
    gearman[gearman]
  end

  subgraph tel_acd [Tel-ACD]
    fastagi[fastagi]
    acd_conf[acd-conf-generator]
    acd_server[acd-server]
    acd_app[acd-app]
    audiosocket[audiosocket]
  end

  subgraph tel_bridges [Tel-bridges]
    kamailio_pstn[kamailio-pstn]
    rtpengine[rtpengine]
  end

  subgraph web_services [Web-services]
    omlapp[omlapp]
    daphne[daphne]
    websockets[websockets]
    nginx[nginx]
    kamailio_webrtc[kamailio-webrtc]
  end

  subgraph workers [Workers Django + ACD]
    workers_django[Workers Django]
    call_logger[call-logger]
  end

  subgraph dialer_stack [Dialer-stack]
    dialer_api[dialer-api]
    dialer_workers[Workers Dialer]
    dialer_metrics[dialer-metrics]
  end

  subgraph processing [Processing-services]
    callrec_compressor[callrec-compressor]
    callrec_transcriber[callrec-transcriber]
  end

  backend --> web_services
  backend --> tel_acd
  backend --> dialer_stack
  backend --> workers
  backend --> processing
  tel_acd --> tel_bridges
  tel_acd --> web_services
  dialer_api --> tel_acd
  dialer_api --> web_services
  processing --> backend
```

---

## Operación

El helper `oml_manage.sh` envuelve a `docker compose` sobre la copia de trabajo (`docker-compose.yml` + `.env`):

```bash
# Solo el primer deploy (migraciones, datos, estáticos, Asterisk, admin/admin)
./oml_manage.sh up -d bootstrap

# Operación habitual
./oml_manage.sh up -d
./oml_manage.sh down

./oml_manage.sh logs -f <svc>             # logs de un servicio
./oml_manage.sh status                    # estado y salud de contenedores
./oml_manage.sh reset-pass                # volver a dejar admin/admin
./oml_manage.sh django-runtime-bootstrap  # tras cambiar APP_IMG o plantillas: collectstatic, permisos, regenerar_asterisk
./oml_manage.sh django-commands           # django_commands.sh + django_runtime_bootstrap.sh, con el stack ya creado
```

Equivalente directo sin el helper:

```bash
docker compose up -d
```

Para más detalles (build de imágenes propias, emulador PSTN, firewall) ver [`README.md`](./README.md).
