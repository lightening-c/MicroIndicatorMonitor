# Linux deployment

The dashboard is publicly accessible without an account or password. The service runs as the dedicated, unprivileged `microapp` account and stores runtime data and logs under `data/`.

The server listens on `127.0.0.1:4323`; Nginx terminates HTTPS for `indicator.micro.shuliquant.com`. The service writes runtime data and logs under `data/`.

On a host with Nginx, systemd, Certbot, and the server's Python dependencies installed, run:

```bash
sudo ./deploy/install.sh
```

The installer provisions the service account and systemd unit, configures the HTTP ACME challenge, obtains the Let's Encrypt certificate when needed, and activates the HTTPS Nginx site. The homepage source is in the sibling `shuliquant-home` project; add `https://indicator.micro.shuliquant.com/` there to expose this service from the Shuli Quant homepage.
