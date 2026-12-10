<!--
SPDX-License-Identifier: ISC
-->

<p align="center">
  <img src="docs/opencitations-logo.png" width="112" height="112" alt="OpenCitations logo">
</p>

<h1 align="center">OpenCitations Kubernetes Infrastructure</h1>

<p align="center">
  <a href="http://opencitations.net"><img src="https://img.shields.io/badge/powered%20by-OpenCitations-%239931FC?labelColor=2D22DE" alt="Powered by OpenCitations"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-ISC-e76f42" alt="License: ISC"></a>
  <img src="https://img.shields.io/badge/Kubernetes-Rancher%20%7C%20Fleet-326ce5" alt="Kubernetes, managed with Rancher and Fleet">
  <img src="https://img.shields.io/badge/ingress-Traefik%20v3-24a1c1" alt="Ingress: Traefik v3">
  <img src="https://img.shields.io/badge/SPARQL-QLever-534ab7" alt="SPARQL databases: QLever">
  <img src="https://img.shields.io/badge/deploy.py-Python%203.11-24292f" alt="Deployment script: Python 3.11">
  <a href="https://github.com/opencitations/infrastructure/commits/main"><img src="https://img.shields.io/github/last-commit/opencitations/infrastructure?color=24292f" alt="Last commit"></a>
</p>

This repository contains the Kubernetes manifests and deployment tools for deploying and managing OpenCitations services on a Kubernetes cluster. To begin working with this infrastructure, you'll need to either clone or fork this repository to your own GitHub account.

## Prerequisites

- Python 3.11
- Running Kubernetes cluster with kubectl configured
- Helm package manager
- Git (for Fleet integration)
- Storage system (NFS or alternative)

## Installation Steps

### 1. Database Preparation

The infrastructure relies on three QLever databases:

| Database | Content | Manifest |
|----------|---------|----------|
| Meta | Bibliographic metadata | `manifests/core/01-meta-db-qlever.yaml` |
| Index | Citation data | `manifests/core/02-index-db-qlever.yaml` |
| Provenance | Provenance of the data stored in Meta | `manifests/core/03-provenance-db.yaml` |

Before beginning the deployment, you must prepare the OpenCitations databases:

1. Download the Meta, Index and Provenance databases from https://download.opencitations.net/, selecting the versions labeled "kubernetes ready"
2. Place these databases in your storage system that will be used by the infrastructure (or on the external host, if the provenance database runs outside the cluster)
3. Make note of the storage paths as they will be needed in the configuration

#### Provenance database

The provenance database can run outside or inside the cluster. It is served at `https://sparql.opencitations.net/prov` through Varnish (`prov` backend in `manifests/core/04-varnish-rediscache.yaml`).

- **Outside the cluster** (default): set `PROV_ENDPOINT_IP` and `PROV_ENDPOINT_PORT` in `.env`. `03-provenance-db.yaml` creates the `oc-prov-service` Service pointing to that address. The cluster nodes must be able to reach it (routing, NAT, firewall).
- **Inside the cluster**: replace `03-provenance-db.yaml` with your own QLever Deployment and Service. Keep the Service name `oc-prov-service` on port 80, so the Varnish configuration does not need changes.

### 2. Environment Configuration

Create and configure your environment file:

```bash
cp .env.example .env
```

Edit the `.env` file with your specific configurations for services, infrastructure, and Git integration.

### 3. Storage Configuration

#### For NFS Storage:
1. Edit `preliminary/00-secrets.yaml` with your NFS configuration
2. Modify `preliminary/02-storage.yaml` with your NFS paths and settings
3. Ensure the following variables are properly set in `.env`:
   - `NFS_SERVER`
   - `NFS_CERT_PATH`
   - `NFS_DATA_PATH`
   - `NFS_LOG_PATH`
   - `NFS_LOG_TRAEFIK_SUBPATH`

#### For Alternative Storage:
1. Modify both `preliminary/00-secrets.yaml` and `preliminary/02-storage.yaml` to match your storage system's requirements
2. Update the corresponding storage variables in `.env`

### 4. Traefik Configuration

1. Edit `preliminary/03-traefik-values.yaml`:
   - Modify `additionalArguments` section for HTTPS certificate configuration
   - If not using MetalLB, for instance in a Cloud environment, remove the MetalLB-specific configurations
2. Set `TRAEFIK_CHART_VERSION` in `.env`: `deploy.py -i` installs and upgrades exactly that version of the Traefik Helm chart. To change version, read the chart's upgrade notes first (some versions require upgrading the CRDs before the chart).

### 5. Domain Configuration

Update the domain addresses in .env configuration file:
- Web service manifests
- API service manifests
- Any other services with web addresses
- `BASE_DOMAIN`: Varnish rate-limits the hosts that end with it. Varnish routes each host using the same `*_BASE_URL` values

### 6. Services system requirements

Configure your service requirements in the `.env` file. Each service has specific resource needs that should be adjusted based on your infrastructure capacity.

Important considerations:
- CPU and memory requests should be set according to your cluster's available resources
- Storage sizes should accommodate your data requirements plus growth
- Service versions should match your deployment requirements
- Ports should be available and not conflict with other services

### 7. WordPress Configuration (OPTIONAL)

The OpenCitations infrastructure currently features a showcase website developed on WordPress. To set up a showcase site using this same technological approach, enable the `wordpress` component (see [Optional components](#optional-components)) and update the WordPress configuration parameters specified in the .env file.

The infrastructure includes an automated backup system for WordPress using rclone and pCloud storage (`backup` component, `manifests/backup/14-wp-backup.yaml`). The system performs daily backups of:
- WordPress database (SQL dump)
- WordPress files
- MariaDB raw data

Configure the backup system by setting the appropriate variables in your `.env`:
```ini
WORDPRESS_SUBPATH=wordpress_prod
MARIADB_SUBPATH=mariadb_prod
BACKUP_SCHEDULE="0 2 * * *"
BACKUP_RETENTION_DAYS=90
PCLOUD_BACKUP_FOLDER=backup/wordpress
RCLONE_CONFIG=your_base64_encoded_config
```

To install WordPress and/or the backup system, enable the `wordpress` and `backup` components.

WP backup info ---> docs/wp-backup.md
Redis token implementation info ---> docs/oc-api-token.md

### 8. Fleet Integration

Fleet provides automated deployment capabilities through Git repository monitoring.

#### Fleet Repository Setup

1. Create a **private** Git repository for your production manifests
2. Configure Fleet variables in `.env`:
```bash
PRIVATE_REPO_URL=https://github.com/your-org/your-repo
GIT_USERNAME=your-username
GIT_TOKEN=your-personal-access-token
```

#### Fleet Configuration in Rancher

##### If using Rancher:

1. Navigate to Rancher UI → Continuous Delivery
2. Create a new Git Repository with:
   - Name: opencitations-fleet
   - Repository URL: Your private repository URL
   - Branch: main
   - Paths: ./ (root directory)
   - Target cluster: Your cluster name

##### If using standalone Fleet:

1. Create a Fleet configuration file `fleet.yaml`:
```yaml
defaultNamespace: default
targetCustomizations:
  - name: production
    clusterSelector:
      matchLabels:
        environment: production
```

2. Apply the configuration:
```bash
kubectl apply -f fleet.yaml
```

### 9. Deployment

Install Python dependencies:
```bash
pip3.11 install -r requirements.txt
```

The deployment script (`deploy.py`) provides several options:

```bash
python3.11 ./deploy.py -i    # Initialize infrastructure
python3.11 ./deploy.py -p    # Preview manifest or preliminary files with variable substitution
python3.11 ./deploy.py -f    # Create Fleet-ready production files
python3.11 ./deploy.py -c    # Choose the optional components (saved in .env)
python3.11 ./deploy.py       # Deploy the core services and the enabled optional components
python3.11 ./deploy.py <manifests/core/0x-manifest.yaml>  # Deploy a specific manifest file
```

#### Optional components

`manifests/core/` is always deployed. Each optional component has its own folder, described in `components.yaml`:

| Component | Folder | What it adds | Requires |
|-----------|--------|--------------|----------|
| `wordpress` | `manifests/wordpress/` | OpenCitations website on WordPress, with MariaDB and the redirects of the main domain | |
| `tokens` | `manifests/tokens/` | API access tokens: Redis token store, auth service, Traefik ForwardAuth on the API | `wordpress` |
| `backup` | `manifests/backup/` | Daily WordPress backup to pCloud | `wordpress` |
| `statistics` | `manifests/statistics/` | Monthly job that turns the Traefik access log into the statistics data | |
| `staging` | `manifests/staging/` | Staging copies of Search, SPARQL, Download, API and LDD | |

Enable them in `.env`, or choose them interactively with `python3.11 ./deploy.py -c`:

```ini
OPTIONAL_COMPONENTS=wordpress,tokens,backup,statistics
```

Every command (`deploy.py`, a single manifest, `-p`, `-f`) uses this list. `deploy.py` stops before applying anything if a component is unknown, misses a required component, or misses a variable in `.env`. A manifest of a disabled component is not deployed.

Core files that depend on a component use conditional blocks, resolved before the `${VAR}` substitution:

```
#@if wordpress
...
#@endif
```

> [!WARNING]
> With Fleet, disabling a component deletes its resources from the cluster. `deploy.py -f` lists them and asks for confirmation.

#### Initialize Infrastructure

The first time you deploy, you'll need to initialize the infrastructure by deploying all manifests in the `preliminary` folder.  Use the `-i` switch with the `deploy.py` script to do this:

```bash
./deploy.py -i
```

This will guide you through:
1. Creating Kubernetes secrets
2. Setting up MetalLB (if used)
3. Configuring storage
4. Installing Traefik and its middlewares (`preliminary/05-traefik-middlewares.yaml`, e.g. HSTS)
5. Setting up the Traefik dashboard (optional)

#### Preview Configuration
```bash
python3.11 ./deploy.py -p <manifests/core/0x-manifest.yaml>  # Preview how variables will be substituted
```
This allows you to verify your configuration before deployment by showing how environment variables will be substituted in your YAML files.

#### Deploy Using Fleet
```bash
python3.11 ./deploy.py -f  # For Fleet-managed deployments
```
This will process all manifests and push them to your Fleet repository.

To configure Fleet, use the section in .env.example:

```bash
PRIVATE_REPO_URL=https://github.com/username/private-repo.git
GIT_USERNAME=your-username
GIT_TOKEN=your-personal-access-token
```

#### Direct Deployment

If you've cloned the repository within a server in the Kubernetes cluster, you can deploy the manifests directly using these commands (remember to initialize the infrastructure first).

```bash
python3.11 ./deploy.py                                 # Deploy the core and the enabled components
python3.11 ./deploy.py manifests/core/0x-manifest.yaml  # Deploy a specific service
```

## Troubleshooting

If you encounter issues during deployment:

1. Check the logs of the deployment script
2. Verify your environment variables in `.env`
3. Ensure all prerequisites are properly installed
4. Check your Kubernetes cluster's status and connectivity
5. Verify storage system accessibility

For more detailed troubleshooting, consult the Kubernetes and Fleet documentation.