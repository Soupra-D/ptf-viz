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

volumes:
  portfolio_data:
```

> **Note on Building inside Portainer:**  
> If your Portainer instance pulls directly from a Git repository or local folder build context, ensure the Dockerfile is present. If you prefer to push a pre-built image to a container registry (like Docker Hub or a private registry), replace the `build: .` block with `image: your-registry/portfolio:latest`.

8. Scroll down and click **Deploy the stack**.

---

## Step 3: Accessing the Dashboard

Once the stack is successfully deployed and running:
- Open your browser and go to:  
  👉 **`http://192.168.1.111:8000`** (or replace with your Proxmox node/VM IP if Portainer proxies it differently).
- On first load, go to **Import** to upload your transactions CSV, or click **Load demo portfolio** to test right away.
- All database records are safely persisted via the Docker volume `portfolio_data`.
