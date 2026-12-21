# Deploying Folio to Portainer & Proxmox

This guide explains how to package this portfolio dashboard in Docker and deploy it as a **Stack** in Portainer running on your Proxmox server (`http://192.168.1.111:9000`).

---

## Step 1: Push or Transfer Project Files to your Server / Environment

Ensure that the following files are present in your deployment directory:
1. `Dockerfile`
2. `docker-compose.yml` (or your stack configuration)
3. All the Python source files, static assets, and templates.

---

## Step 2: Deploy as a Stack in Portainer

Portainer stacks use Docker Compose files to manage multi-container applications (or single-container services with persistent volumes).

1. Open your browser and navigate to your Portainer server:  
   👉 **`http://192.168.1.111:9000`**
2. Log in with your Portainer administrator credentials.
3. Select your **Environment** (usually labeled as `primary` or your Docker local endpoint).
4. In the left-hand sidebar, click on **Stacks**.
5. Click the **+ Add stack** button in the top right corner.
6. Give your stack a name (e.g., `portfolio-dashboard`).
7. In the **Web editor** text box, paste the contents of your `docker-compose.yml`:

```yaml
version: "3.8"

services:
  portfolio:
    build:
      context: . # Or use an image from a registry if you push it there first, e.g. image: yourregistry/portfolio:latest
    container_name: portfolio-dashboard
    restart: unless-stopped
    ports:
      - "8000:8000"
    volumes:
      - portfolio_data:/app/data
    environment:
      - PYTHONUNBUFFERED=1
      # First-boot administrator; the password must be changed on first sign-in.
      - FOLIO_ADMIN_USERNAME=${FOLIO_ADMIN_USERNAME:-admin}
      - "FOLIO_ADMIN_PASSWORD=${FOLIO_ADMIN_PASSWORD:?Set FOLIO_ADMIN_PASSWORD in .env or the environment (minimum 12 characters)}"
      # Enable when Folio is served over HTTPS (or X-Forwarded-Proto: https is set):
      # - FOLIO_COOKIE_SECURE=1
      # Optional session lifetime in seconds (300–7776000, default 7 days):
      # - FOLIO_SESSION_TTL=604800

volumes:
  portfolio_data:
```

> **Note on Building inside Portainer:**  
> If your Portainer instance pulls directly from a Git repository or local folder build context, ensure the Dockerfile is present. If you prefer to push a pre-built image to a container registry (like Docker Hub or a private registry), replace the `build: .` block with `image: your-registry/portfolio:latest`.

Before deploying, supply the initial administrator password:
- For `docker compose` locally, copy `.env.example` to `.env` and replace `FOLIO_ADMIN_PASSWORD` with a unique password of at least 12 characters. The `.env` file is already ignored by git.
- For Portainer, add `FOLIO_ADMIN_PASSWORD` (and optionally `FOLIO_ADMIN_USERNAME`, default `admin`) in the stack's **Environment variables** section.
- Compose refuses to start without `FOLIO_ADMIN_PASSWORD`. Folio rejects the example placeholder password and requires the new administrator to change the password on first sign-in.

> **About Portainer's `stack.env file operation` notice:** This is an informational banner shown under **Environment variables**, not a deployment error. It only applies when the Compose file itself references `env_file: stack.env`. Folio uses `environment:` substitution from the values set in Portainer's **Environment variables** section, so you do not need to commit a `stack.env` or `.env` file to Git.
>
> For **Repository** deployment choose your branch (for example `feat/auth-multi-user`) and Compose path `docker-compose.yml`. Add `FOLIO_ADMIN_PASSWORD` in **Environment variables**, then click **Deploy the stack**. If deployment truly fails, check the red Portainer error or container logs; a missing variable appears as `required variable FOLIO_ADMIN_PASSWORD is missing` and means the variable was not added with that exact name.

8. Scroll down and click **Deploy the stack**.

---

## Step 3: Accessing the Dashboard

Once the stack is successfully deployed and running:
- Open your browser and go to:  
  👉 **`http://192.168.1.111:8000`** (or replace with your Proxmox node/VM IP if Portainer proxies it differently).
- Sign in with the bootstrap administrator username (`FOLIO_ADMIN_USERNAME`, default `admin`) and `FOLIO_ADMIN_PASSWORD`.
- Folio immediately redirects you to **Account → Change password**. Choose a new password before using any other page; the initial password cannot be reused. After the change you are signed out, so sign in again with the new password.
- The bootstrap variables are only used when `data/accounts.sqlite3` has no users. After the first sign-in and password change they are ignored on later restarts. The first account keeps `data/portfolio.db`; additional users created from **Account → Users** receive isolated databases under `data/users/`.
- Go to **Import** to upload your transactions CSV, or click **Load demo portfolio** to test right away.
- All account records, sessions and per-user portfolio databases are persisted via the Docker volume `portfolio_data` (`/app/data`).

## Step 4: Exposing it as a SaaS

Before sharing Folio outside a trusted local network:
- Put Folio behind an HTTPS-terminating reverse proxy (Caddy, Nginx, Traefik or your cloud load balancer). Forward `X-Forwarded-Proto: https` or set `FOLIO_COOKIE_SECURE=1`.
- Do not publish port 8000 directly to the internet; bind it to the proxy/private network instead.
- Back up the whole `/app/data` volume, including `accounts.sqlite3`, `portfolio.db` and `users/`.
- Set `FOLIO_SESSION_TTL` if you want sessions shorter or longer than the default 7 days.
- Treat `FOLIO_ADMIN_PASSWORD` as a one-time bootstrap secret and do not reuse it as the final administrator password. It is never stored in plaintext by Folio; after the forced change, only the `scrypt` hash of the new password remains in `data/accounts.sqlite3`.
- Account lockout, forced initial password change, administrator unlock and per-user data isolation are built in. Public self-service signup and billing are not included; administrators create accounts from the **Account** page.
