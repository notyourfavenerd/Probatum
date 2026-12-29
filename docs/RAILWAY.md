# Deploying on Railway

One service runs both the API and the worker (`python -m probatum.run_services`),
with a Railway PostgreSQL database. Keep it at one replica.

This setup has not yet been verified on a live Railway deployment.

## Before you start

- **Memory:** ClamAV recommends 3 GiB or more of RAM. The Free (0.5 GB) and
  Trial (1 GB) limits are below that.
- **Startup:** the virus database downloads before the server starts.
  `railway.json` allows 600 seconds for the health check.

## Steps

1. Create a project, add PostgreSQL, then add this repository as a service.
2. Attach a volume to the app service, mounted at `/data`.
3. Generate a public domain for the service.
4. Set the variables below, then deploy.

## Variables

Replace `Postgres` if your database service has another name.

```
PROBATUM_ENV=production
PROBATUM_DB=${{Postgres.DATABASE_URL}}?sslmode=require
PROBATUM_AUTH_SECRET=<48+ random characters>
PROBATUM_OBJECT_SIGNING_SECRET=<a different 48+ random characters>
PROBATUM_ALLOWED_HOSTS=<your-domain>,healthcheck.railway.app
PROBATUM_REQUIRE_MALWARE_SCAN=1
PROBATUM_OBJECT_STORE=local
PROBATUM_OBJECT_STORE_ROOT=/data/probatum-objects
PROBATUM_LOCAL_OBJECT_STORE_ENCRYPTED=1
PROBATUM_CLIENT_IP_HEADER=X-Real-IP
RAILWAY_RUN_UID=0
PRIMARY_BASE_URL=<OpenAI-compatible endpoint>
PRIMARY_API_KEY=<key>
PRIMARY_MODEL=<model>
EVAL_MODEL=<model>
```

Generate each secret with
`python -c "import secrets; print(secrets.token_urlsafe(48))"`.

Do not set `PORT`; Railway provides it. Leave `PROBATUM_INLINE_JOBS` unset.

`PROBATUM_LOCAL_OBJECT_STORE_ENCRYPTED=1` states that the volume is encrypted.
Confirm this with Railway before setting it.

`RAILWAY_RUN_UID=0` is needed because Railway mounts volumes as root. It runs the
whole app as root, including the parsing of uploaded files. To avoid that, use S3
storage (`PROBATUM_OBJECT_STORE=s3` and the `PROBATUM_S3_*` variables in
`.env.example`), attach no volume and omit this variable. The virus database then
downloads again on each new deployment.

## Check the deployment

1. `https://<your-domain>/ready` returns `"ok": true` with `worker_count` of 1.
2. Register an account and run a short task to completion.
3. Upload a small document and confirm it is not quarantined. Scans have a
   20-second limit, which a small instance may exceed.
