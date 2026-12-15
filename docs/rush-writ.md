# Writ Deployment

[Writ](https://github.com/rash-framework/writ-community) is a collaborative editor for RASH papers. It runs with
[rocs](https://github.com/rash-framework/rocs), which exports papers to LaTeX and PDF.

Writ is **not part of the default installation**: it is not a component in `components.yaml`, so `deploy.py`
and `deploy.py -f` never deploy it. You apply its manifest by hand, as described below.

## How it works

| Host | Serves | Through |
|------|--------|---------|
| `WRIT_BASE_URL` (e.g. `writ.opencitations.net`) | the web app (port 8543) | Traefik, straight to Writ |
| `WRIT_API_BASE_URL` (e.g. `writ-api.opencitations.net`) | the API and the live collaboration (WebSocket, port 8544) | Traefik, straight to Writ |
| none | rocs (port 8545), used only by Writ | inside the cluster |

- Writ is **not behind Varnish**: its pages are per person and the collaboration is a WebSocket.
- One pod only, never two at once (also not during an update): Writ keeps one SQLite file and the open papers in memory.
- Data lives in `/data/writ.sqlite`, on the NFS share in the folder `WRIT_SUBPATH`.
- HSTS and the HTTP to HTTPS redirect come from Traefik, as for every other service.

## Requirements

- DNS: `WRIT_BASE_URL` and `WRIT_API_BASE_URL` point to the Traefik IP, before deploying (the certificates use the HTTP challenge).
- Writ **0.1.8 or later**: the API addresses are read when the container starts (`PUBLIC_API_URL`, `PUBLIC_COLLAB_URL`), so any image works without build arguments.
- The NFS share must let root change the owner of the data folder (no `root_squash` on that export): the init container hands it to the `node` user (uid 1000) of the image.
- For the nightly backup: the `backup` component enabled, because the backup reuses its rclone configuration for pCloud (Secret `pcloud-config`).

## 1. Variables for `.env`

```ini
#-----> Writ
WRIT_IMAGE=ghcr.io/rash-framework/writ
WRIT_VERSION=sha-54294d9
# Pinned rocs image: rocs has no releases, so use a digest (docker buildx imagetools inspect ghcr.io/rash-framework/rocs:latest)
WRIT_ROCS_IMAGE=ghcr.io/rash-framework/rocs@sha256:<digest>
WRIT_BASE_URL=writ.opencitations.net
WRIT_API_BASE_URL=writ-api.opencitations.net
# Folder of the NFS share with Writ's data (the SQLite database)
WRIT_SUBPATH=writ_prod
# Password of the "admin" account, created on the first start only
WRIT_ADMIN_PASSWORD=
# DOI lookup services and their order (Writ versions that read DOI_SOURCES)
WRIT_DOI_SOURCES=opencitations,openalex,doi.org
# Optional: sign in with Discord (all three empty = Discord login off)
WRIT_DISCORD_CLIENT_ID=
WRIT_DISCORD_CLIENT_SECRET=
WRIT_DISCORD_GUILD_ID=
# pCloud folder of the nightly backup: Writ's own, never the WordPress one (old copies in it are deleted)
WRIT_PCLOUD_BACKUP_FOLDER=OC_BKP/writ_backup
```

## 2. Manifest

Save it as `add-on/writ/writ.yaml`: the `${...}` values are filled in from `.env` by `deploy.py`.

```yaml
# Writ: collaborative editor for RASH papers, plus rocs for LaTeX and PDF export. See docs/writ.md.
apiVersion: v1
kind: Secret
metadata:
  name: writ-secret
  namespace: default
  labels:
    app: writ
type: Opaque
stringData:
  ADMIN_PASSWORD: "${WRIT_ADMIN_PASSWORD}"
  DISCORD_CLIENT_ID: "${WRIT_DISCORD_CLIENT_ID}"
  DISCORD_CLIENT_SECRET: "${WRIT_DISCORD_CLIENT_SECRET}"
  DISCORD_GUILD_ID: "${WRIT_DISCORD_GUILD_ID}"
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: writ
  namespace: default
  labels:
    app: writ
spec:
  # One SQLite file and the open papers in memory: never two pods at once, also not during an update.
  replicas: 1
  strategy:
    type: Recreate
  selector:
    matchLabels:
      app: writ
  template:
    metadata:
      labels:
        app: writ
    spec:
      initContainers:
        # The image runs as "node" (uid 1000): hand it its data folder on the NFS share.
        - name: writ-data-owner
          image: busybox:1.37
          command: ["sh", "-c", "chown 1000:1000 /data"]
          volumeMounts:
            - name: writ-data
              mountPath: /data
              subPath: ${WRIT_SUBPATH}
      containers:
        - name: writ
          image: ${WRIT_IMAGE}:${WRIT_VERSION}
          imagePullPolicy: IfNotPresent
          ports:
            - containerPort: 8543
              name: web
              protocol: TCP
            - containerPort: 8544
              name: api
              protocol: TCP
          env:
            - name: WEB_ORIGIN
              value: "https://${WRIT_BASE_URL}"
            # Where browsers reach the API and the collaboration (read at start, Writ 0.1.8+)
            - name: PUBLIC_API_URL
              value: "https://${WRIT_API_BASE_URL}"
            - name: PUBLIC_COLLAB_URL
              value: "wss://${WRIT_API_BASE_URL}"
            - name: DOI_SOURCES
              value: "${WRIT_DOI_SOURCES}"
            - name: ROCS_URL
              value: "http://writ-rocs-service:8545"
          envFrom:
            - secretRef:
                name: writ-secret
          readinessProbe:
            httpGet:
              path: /api/ops
              port: api
            initialDelaySeconds: 5
            periodSeconds: 10
          resources:
            limits:
              cpu: 2
              memory: "4Gi"
            requests:
              memory: 512Mi
              cpu: 250m
          volumeMounts:
            - name: writ-data
              mountPath: /data
              subPath: ${WRIT_SUBPATH}
      volumes:
        - name: writ-data
          persistentVolumeClaim:
            claimName: ${STORAGE_PVC}
      dnsPolicy: ClusterFirst
      restartPolicy: Always
---
apiVersion: v1
kind: Service
metadata:
  name: writ-service
  namespace: default
  labels:
    app: writ
spec:
  selector:
    app: writ
  ports:
    - name: web
      port: 8543
      protocol: TCP
      targetPort: web
    - name: api
      port: 8544
      protocol: TCP
      targetPort: api
  type: ClusterIP
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: writ-rocs
  namespace: default
  labels:
    app: writ-rocs
spec:
  replicas: 1
  selector:
    matchLabels:
      app: writ-rocs
  template:
    metadata:
      labels:
        app: writ-rocs
    spec:
      containers:
        - name: writ-rocs
          # Pinned by digest in .env: the same rocs on every restart
          image: ${WRIT_ROCS_IMAGE}
          imagePullPolicy: IfNotPresent
          ports:
            - containerPort: 8545
              name: http
              protocol: TCP
          resources:
            limits:
              cpu: 2
              memory: "4Gi"
            requests:
              memory: 512Mi
              cpu: 250m
      dnsPolicy: ClusterFirst
      restartPolicy: Always
---
# Only Writ calls rocs: no route from outside.
apiVersion: v1
kind: Service
metadata:
  name: writ-rocs-service
  namespace: default
  labels:
    app: writ-rocs
spec:
  selector:
    app: writ-rocs
  ports:
    - name: http
      port: 8545
      protocol: TCP
      targetPort: http
  type: ClusterIP
---
apiVersion: traefik.io/v1alpha1
kind: IngressRoute
metadata:
  name: writ
  namespace: default
  labels:
    app: writ
spec:
  entryPoints:
    - websecure
  routes:
    - kind: Rule
      match: Host(`${WRIT_BASE_URL}`)
      services:
        - name: writ-service
          port: 8543
    - kind: Rule
      match: Host(`${WRIT_API_BASE_URL}`)
      services:
        - name: writ-service
          port: 8544
  tls:
    certResolver: myresolver
---
apiVersion: traefik.io/v1alpha1
kind: IngressRoute
metadata:
  name: writ-http-only
  namespace: default
  labels:
    app: writ
spec:
  entryPoints:
    - web
  routes:
    - kind: Rule
      match: Host(`${WRIT_BASE_URL}`) || Host(`${WRIT_API_BASE_URL}`)
      middlewares:
        - name: redirect-to-https
      services:
        - name: writ-service
          port: 8543
```

## 3. Nightly backup (optional)

Save it as `add-on/writ/writ-backup.yaml`. Every night it copies Writ's data folder to pCloud:

- SQLite databases through sqlite3's backup API, a consistent copy even while Writ writes, then checked with `PRAGMA integrity_check`;
- every other file as it is;
- one `writ_<date>.tar.gz` per night in `WRIT_PCLOUD_BACKUP_FOLDER`. Copies older than 30 days are deleted from that folder, so it must be Writ's alone.

It reuses the rclone configuration of the WordPress backup (Secret `pcloud-config`, remote `pcloud`), so the
`backup` component must be enabled. The archives are not encrypted, like the WordPress backups.

```yaml
# Nightly backup of Writ's data folder to pCloud. See docs/writ.md.
apiVersion: v1
kind: ConfigMap
metadata:
  name: writ-backup-scripts
  namespace: default
  labels:
    app: writ-backup
data:
  backup.sh: |
    #!/bin/sh
    set -e
    [ -n "$(ls -A /data)" ] || { echo "Nothing to back up: is WRIT_SUBPATH the right folder?"; exit 1; }
    apk add --no-cache sqlite > /dev/null
    STAGE=/backup/stage
    mkdir -p "$STAGE"
    cd /data
    # SQLite's own side files (-journal, -wal, -shm) are left out: the backup API already gives a consistent database.
    find . -type f ! -name '*-journal' ! -name '*-wal' ! -name '*-shm' | while read -r f; do
      mkdir -p "$STAGE/$(dirname "$f")"
      if [ "$(head -c 15 "$f")" = "SQLite format 3" ]; then
        sqlite3 -readonly "$f" ".backup '$STAGE/$f'"
        [ "$(sqlite3 "$STAGE/$f" 'PRAGMA integrity_check')" = ok ] || { echo "Integrity check failed: $f"; exit 1; }
        echo "Database $f"
      else
        cp -p "$f" "$STAGE/$f"
        echo "File $f"
      fi
    done
    NAME="writ_$(date -u +%Y%m%d_%H%M%S).tar.gz"
    tar czf "/backup/$NAME" -C "$STAGE" .
    rclone --config /config/rclone/rclone.conf copy "/backup/$NAME" "$REMOTE"
    rclone --config /config/rclone/rclone.conf delete "$REMOTE" --min-age "$RETENTION_DAYS"d
    echo "Uploaded $NAME"
---
apiVersion: batch/v1
kind: CronJob
metadata:
  name: writ-backup
  namespace: default
  labels:
    app: writ-backup
spec:
  schedule: "0 3 * * *" # every night at 03:00, cluster time (usually UTC)
  successfulJobsHistoryLimit: 3
  failedJobsHistoryLimit: 3
  concurrencyPolicy: Forbid
  jobTemplate:
    spec:
      backoffLimit: 2
      template:
        metadata:
          labels:
            app: writ-backup
        spec:
          restartPolicy: OnFailure
          securityContext:
            runAsUser: 0 # apk add needs root, like the WordPress backup
          containers:
            - name: backup
              image: rclone/rclone:1.65
              imagePullPolicy: IfNotPresent
              command: ["/bin/sh", "/scripts/backup.sh"]
              env:
                - name: REMOTE
                  value: "pcloud:${WRIT_PCLOUD_BACKUP_FOLDER}"
                - name: RETENTION_DAYS
                  value: "30"
              resources:
                limits:
                  cpu: 1
                  memory: "2Gi"
                requests:
                  memory: 128Mi
                  cpu: 100m
              volumeMounts:
                # Writ's data folder, read-only: the backup cannot change it.
                - name: nfs-data
                  mountPath: /data
                  subPath: ${WRIT_SUBPATH}
                  readOnly: true
                - name: backup
                  mountPath: /backup
                - name: scripts
                  mountPath: /scripts
                - name: rclone-config
                  mountPath: /config/rclone
                  readOnly: true
          volumes:
            - name: nfs-data
              persistentVolumeClaim:
                claimName: ${STORAGE_PVC}
            - name: backup
              emptyDir: {}
            - name: scripts
              configMap:
                name: writ-backup-scripts
                defaultMode: 0755
            - name: rclone-config
              secret:
                secretName: pcloud-config # the WordPress backup's rclone config (manifests/backup/14-wp-backup.yaml)
                defaultMode: 0600
```

## 4. Install

```bash
python3.11 ./deploy.py -p add-on/writ/writ.yaml          # check how the variables are filled in
python3.11 ./deploy.py add-on/writ/writ.yaml
python3.11 ./deploy.py add-on/writ/writ-backup.yaml      # optional
```

Then check:

```bash
kubectl -n default rollout status deployment/writ
kubectl -n default logs deployment/writ | grep -i admin   # "created admin" on the first start
```

Open `https://<WRIT_BASE_URL>` and sign in as `admin` with `WRIT_ADMIN_PASSWORD`.

To test the backup without waiting for the night:

```bash
kubectl -n default create job writ-backup-test --from=cronjob/writ-backup
kubectl -n default logs -f job/writ-backup-test
kubectl -n default delete job writ-backup-test
```

## Update

Change `WRIT_VERSION` in `.env`, then apply `add-on/writ/writ.yaml` again. The pod is replaced (strategy
`Recreate`), so Writ is down for a few seconds.

## Restore from a backup

```bash
kubectl -n default scale deployment/writ --replicas=0
```

1. Download `writ_YYYYmmdd_HHMMSS.tar.gz` from `WRIT_PCLOUD_BACKUP_FOLDER` on pCloud and extract it: `tar xzf writ_*.tar.gz`.
2. Put the files back in the NFS folder `WRIT_SUBPATH`, owner `1000:1000`. Delete `writ.sqlite-journal` if there is one.

```bash
kubectl -n default scale deployment/writ --replicas=1
```

## Remove

```bash
kubectl -n default delete deploy,svc,ingressroute,secret,cronjob,configmap -l 'app in (writ, writ-rocs, writ-backup)'
```

The data folder on the NFS share is not touched.
