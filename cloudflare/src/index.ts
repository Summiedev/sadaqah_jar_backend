import { DurableObject } from "cloudflare:workers";

/**
 * Cloudflare Containers gateway for Mizan.
 *
 * One Durable Object class manages two long-lived containers built from the
 * existing backend Dockerfile:
 *   - "api"    -> uvicorn (HTTP + WebSockets) on port 8000
 *   - "worker" -> Celery worker consuming all four application queues
 *
 * Celery beat is replaced by Worker Cron Triggers, which call the internal
 * `/internal/cron/*` endpoints on the API container.
 */

const API_PORT = 8000;
const MAX_INACTIVITY_TIMEOUT_MS = 6 * 60 * 60 * 1000;

const CONTAINER_ENV_KEYS = [
  "APP_NAME",
  "ENV",
  "DATABASE_URL",
  "REDIS_URL",
  "JWT_SECRET",
  "ACCESS_TOKEN_EXPIRE_MINUTES",
  "CORS_ORIGINS",
  "DB_POOL_SIZE",
  "DB_MAX_OVERFLOW",
  "DB_POOL_TIMEOUT",
  "DB_POOL_RECYCLE",
  "DB_STATEMENT_TIMEOUT_MS",
  "REDIS_MAX_CONNECTIONS",
  "LOG_LEVEL",
  "CELERY_READINESS_REQUIRED",
  "CELERY_INSPECT_TIMEOUT_SECONDS",
  "APP_URL",
  "GOOGLE_CLIENT_ID",
  "GOOGLE_CLIENT_SECRET",
  "GOOGLE_REDIRECT_URI",
  "RESEND_API_KEY",
  "FROM_EMAIL",
  "SMTP_HOST",
  "SMTP_PORT",
  "SMTP_USER",
  "SMTP_PASSWORD",
  "PRAYER_CALCULATION_METHOD",
  "PRAYER_API_TIMEOUT_SECONDS",
  "FCM_SERVICE_ACCOUNT_JSON",
  "QF_CLIENT_ID",
  "QF_CLIENT_SECRET",
  "QF_ENV",
  "S3_ENDPOINT_URL",
  "S3_ACCESS_KEY",
  "S3_SECRET_KEY",
  "S3_BUCKET",
  "S3_REGION",
  "S3_USE_SSL",
  "INTERNAL_CRON_SECRET",
  "BACKUP_RETENTION_DAYS",
] as const;

const CONTAINER_SECRET_ENV_KEYS = [
  "DATABASE_URL",
  "REDIS_URL",
  "JWT_SECRET",
  "GOOGLE_CLIENT_ID",
  "GOOGLE_CLIENT_SECRET",
  "RESEND_API_KEY",
  "SMTP_PASSWORD",
  "FCM_SERVICE_ACCOUNT_JSON",
  "QF_CLIENT_ID",
  "QF_CLIENT_SECRET",
  "S3_ACCESS_KEY",
  "S3_SECRET_KEY",
  "S3_PUBLIC_ENDPOINT_URL",
  "INTERNAL_CRON_SECRET",
] as const;

type ContainerRole = "api" | "worker";
type InstanceType =
  | "lite"
  | "basic"
  | "standard-1"
  | "standard-2"
  | "standard-3"
  | "standard-4";

interface Env {
  MIZAN_CONTAINER: DurableObjectNamespace;
  CONTAINER_INSTANCE_TYPE?: string;
  API_INACTIVITY_TIMEOUT_MS?: string;
  WORKER_INACTIVITY_TIMEOUT_MS?: string;
  INTERNAL_CRON_SECRET?: string;
  [key: string]: unknown;
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function buildContainerEnv(env: Env): Record<string, string> {
  const result: Record<string, string> = {};
  for (const key of CONTAINER_ENV_KEYS) {
    const value = env[key];
    if (typeof value === "string" && value.length > 0) {
      result[key] = value;
    }
  }
  // These only ever live in Wrangler *secrets* (the non-secret `vars` block
  // in wrangler.jsonc). On Cloudflare, `env.X` reads secrets fine, but passing
  // them into a container requires them in the container's env map, so add
  // them explicitly and fail loudly if a deployment forgot to set one.
  for (const key of CONTAINER_SECRET_ENV_KEYS) {
    const value = env[key];
    if (typeof value === "string" && value.length > 0) {
      result[key] = value;
    } else if (
      key === "FCM_SERVICE_ACCOUNT_JSON" ||
      key === "INTERNAL_CRON_SECRET" ||
      key === "DATABASE_URL"
    ) {
      console.error(`Required secret ${key} is missing; container features that need it will fail`);
    }
  }
  return result;
}

function instanceType(env: Env): InstanceType {
  const raw = (env.CONTAINER_INSTANCE_TYPE ?? "basic").trim();
  const allowed: InstanceType[] = [
    "lite",
    "basic",
    "standard-1",
    "standard-2",
    "standard-3",
    "standard-4",
  ];
  return (allowed as string[]).includes(raw) ? (raw as InstanceType) : "basic";
}

function timeoutMs(env: Env, key: string, fallbackMs: number): number {
  const raw = env[key];
  const parsed = typeof raw === "string" ? Number.parseInt(raw, 10) : NaN;
  if (!Number.isFinite(parsed) || parsed <= 0) {
    return fallbackMs;
  }
  return Math.min(parsed, MAX_INACTIVITY_TIMEOUT_MS);
}

export class MizanContainer extends DurableObject<Env> {
  private readonly role: ContainerRole;
  private startingApi: Promise<void> | undefined;
  private startingWorker: Promise<void> | undefined;
  private monitoring: Promise<void> | undefined;

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    this.role = ctx.id.name === "worker" ? "worker" : "api";

    const container = ctx.container;
    if (container?.running) {
      if (this.role === "api") {
        void ctx.blockConcurrencyWhile(() =>
          container.setInactivityTimeout(this.apiTimeoutMs()),
        );
      } else {
        void ctx.blockConcurrencyWhile(() =>
          container.setInactivityTimeout(this.workerTimeoutMs()),
        );
      }
      this.observeExit();
    }
  }

  private apiTimeoutMs(): number {
    return timeoutMs(this.env, "API_INACTIVITY_TIMEOUT_MS", 15 * 60 * 1000);
  }

  private workerTimeoutMs(): number {
    return timeoutMs(this.env, "WORKER_INACTIVITY_TIMEOUT_MS", MAX_INACTIVITY_TIMEOUT_MS);
  }

  private requireContainer() {
    const container = this.ctx.container;
    if (!container) {
      throw new Error("No container is configured for MizanContainer");
    }
    return container;
  }

  async fetch(request: Request): Promise<Response> {
    const pathname = new URL(request.url).pathname;

    if (this.role === "worker") {
      if (pathname === "/__internal/ensure" || pathname === "/__internal/keepalive") {
        await this.ensureWorkerStarted();
        return new Response(null, { status: 204 });
      }
      return new Response("Not Found", { status: 404 });
    }

    if (pathname === "/__internal/keepalive") {
      await this.ensureApiStarted();
      return new Response(null, { status: 204 });
    }

    await this.ensureApiStarted();

    const incomingUrl = new URL(request.url);
    const forwardedUrl = new URL(request.url);
    forwardedUrl.protocol = "http:";
    forwardedUrl.host = "container";
    const forwarded = new Request(forwardedUrl, request);
    forwarded.headers.delete("host");
    // Uvicorn builds absolute URLs (307 trailing-slash redirects, OAuth
    // callbacks, file links) from the Host header. Without the public host it
    // emits https://container/..., which no client outside the container can
    // resolve, so a request to /notifications or /family died on the redirect.
    forwarded.headers.set("host", incomingUrl.host);
    forwarded.headers.set("x-forwarded-proto", incomingUrl.protocol.replace(":", ""));
    forwarded.headers.set("x-forwarded-host", incomingUrl.host);

    const container = this.requireContainer();
    return container.getTcpPort(API_PORT).fetch(forwarded);
  }

  private async ensureApiStarted(): Promise<void> {
    this.startingApi ??= this.startApiAndWaitForPort().finally(() => {
      this.startingApi = undefined;
    });
    await this.startingApi;
  }

  private async stopIfImageChanged(): Promise<void> {
    const container = this.ctx.container;
    if (!container?.running) {
      return;
    }
    let runningImage: string | undefined;
    try {
      runningImage = (await container.inspect())?.image;
    } catch (error) {
      console.warn(`Mizan ${this.role} inspect failed; keeping container:`, error);
      return;
    }
    const desiredImage = container.images?.base;
    if (!runningImage || !desiredImage || runningImage === desiredImage) {
      return;
    }
    console.log(`Mizan ${this.role} image changed; restarting container`);
    await container.destroy("image-updated");
    await this.monitoring?.catch(() => undefined);
  }

  private async startApiAndWaitForPort(): Promise<void> {
    const container = this.requireContainer();
    await this.stopIfImageChanged();
    if (!container.running) {
      container.start({
        image: container.images.base,
        instance: instanceType(this.env),
        enableInternet: true,
        env: buildContainerEnv(this.env),
      });
      this.observeExit();
    }
    await container.setInactivityTimeout(this.apiTimeoutMs());

    const port = container.getTcpPort(API_PORT);
    let lastError: unknown;
    for (let attempt = 0; attempt < 120; attempt++) {
      try {
        const response = await port.fetch("http://container/health", {
          signal: AbortSignal.timeout(1500),
        });
        await response.body?.cancel();
        if (response.ok) {
          return;
        }
        lastError = new Error(`Health check returned ${response.status}`);
      } catch (error) {
        lastError = error;
      }
      await sleep(250);
    }
    throw new Error("Mizan API container did not become ready on port 8000", {
      cause: lastError,
    });
  }

  private async ensureWorkerStarted(): Promise<void> {
    this.startingWorker ??= this.startWorker().finally(() => {
      this.startingWorker = undefined;
    });
    await this.startingWorker;
  }

  private async startWorker(): Promise<void> {
    const container = this.requireContainer();
    await this.stopIfImageChanged();
    if (!container.running) {
      container.start({
        image: container.images.base,
        instance: instanceType(this.env),
        enableInternet: true,
        env: buildContainerEnv(this.env),
        entrypoint: [
          "celery",
          "-A",
          "app.core.celery_app.celery_app",
          "worker",
          "--loglevel=INFO",
          "--queues=default,notifications,reminders,analytics",
          "--concurrency=2",
          "--max-tasks-per-child=200",
        ],
      });
      this.observeExit();
    }
    await container.setInactivityTimeout(this.workerTimeoutMs());
  }

  private observeExit(): void {
    if (this.monitoring) {
      return;
    }
    const container = this.ctx.container;
    if (!container) {
      return;
    }
    this.monitoring = container
      .monitor()
      .then(() => console.log(`Mizan ${this.role} container exited`))
      .catch((error: unknown) => {
        if (error === "image-updated") {
          console.log(`Mizan ${this.role} container stopped for an image update`);
        } else {
          console.error(`Mizan ${this.role} container failed:`, error);
        }
      })
      .finally(() => {
        this.monitoring = undefined;
      });
    this.ctx.waitUntil(this.monitoring);
  }
}

const CRON_JOBS: Record<string, string> = {
  "5 0 * * *": "schedule-daily-prayer-reminders",
  "0 0 * * 1": "aggregate-weekly-stats",
  "*/5 * * * *": "monitor-celery-queues",
  "17 3 * * *": "backup-database",
  // Self-healing passes: the minute sweep delivers reminders whose ETA task
  // was lost when a container restarted, and the hourly reconcile rebuilds a
  // day whose Salah/Nawafil schedules never got created (provider outage,
  // location granted late, etc.).
  "7 * * * *": "reconcile-reminders",
};

async function ensureContainers(env: Env): Promise<void> {
  const results = await Promise.allSettled([
    env.MIZAN_CONTAINER.getByName("api").fetch("https://container/__internal/keepalive"),
    env.MIZAN_CONTAINER.getByName("worker").fetch("https://container/__internal/ensure"),
  ]);
  for (const result of results) {
    if (result.status === "rejected") {
      console.error("Container keepalive failed:", result.reason);
    }
  }
}

async function dispatchCronJob(env: Env, job: string): Promise<void> {
  const secret = env.INTERNAL_CRON_SECRET;
  if (typeof secret !== "string" || secret.length === 0) {
    console.error(`INTERNAL_CRON_SECRET is not configured; skipping cron job ${job}`);
    return;
  }

  let response: Response;
  try {
    response = await env.MIZAN_CONTAINER.getByName("api").fetch(
      `https://container/internal/cron/${job}`,
      {
        method: "POST",
        headers: {
          "content-type": "application/json",
          "x-internal-cron-secret": secret,
        },
      },
    );
  } catch (error) {
    // A rejected fetch (e.g. while a container is still starting) must not
    // escape as an unhandled rejection; log it so the cron history is clean.
    console.error(`Cron job ${job} request failed:`, error);
    return;
  }

  if (!response.ok) {
    const body = await response.text().catch(() => "");
    console.error(`Cron job ${job} failed with status ${response.status}: ${body}`);
    return;
  }
  await response.body?.cancel();
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const pathname = new URL(request.url).pathname;
    // Internal cron endpoints and container control paths are only reachable
    // from Worker code (cron triggers), never from public internet traffic.
    if (pathname.startsWith("/internal/") || pathname.startsWith("/__internal/")) {
      return new Response("Not Found", { status: 404 });
    }
    return env.MIZAN_CONTAINER.getByName("api").fetch(request);
  },

  async scheduled(controller: ScheduledController, env: Env, ctx: ExecutionContext): Promise<void> {
    if (controller.cron === "* * * * *") {
      // Keep the containers warm AND flush anything that came due. The sweep
      // is what guarantees a reminder is sent even if the worker process was
      // restarted after the reminder was queued with a Celery ETA.
      ctx.waitUntil(
        ensureContainers(env).catch((error) => console.error("Container keepalive failed:", error)),
      );
      ctx.waitUntil(
        dispatchCronJob(env, "deliver-due-reminders").catch((error) =>
          console.error("Due reminder sweep failed:", error),
        ),
      );
      return;
    }

    const job = CRON_JOBS[controller.cron];
    if (!job) {
      console.warn(`Unhandled cron expression: ${controller.cron}`);
      return;
    }
    ctx.waitUntil(dispatchCronJob(env, job).catch((error) => console.error(`Cron job ${job} failed:`, error)));
  },
} satisfies ExportedHandler<Env>;
