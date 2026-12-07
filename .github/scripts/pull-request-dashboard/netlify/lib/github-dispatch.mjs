import crypto from "node:crypto";
import { validateQueueLane } from "./dashboard-queue.mjs";

const GITHUB_API_VERSION = "2022-11-28";
const GITHUB_DISPATCH_API_VERSION = "2026-03-10";
const OWNER = "open-telemetry";
const WORKFLOW_REPOSITORY = "shared-workflows";
const WORKFLOW_REF = "main";
const GITHUB_API_ROOT =
  `https://api.github.com/repos/${OWNER}/${WORKFLOW_REPOSITORY}`;
const DRAIN_WORKFLOW_ID = "pull-request-dashboard-drain.yml";

export function loadDispatcherConfig() {
  const config = {
    clientId: process.env.OTELBOT_SHARED_WORKFLOWS_CLIENT_ID,
    privateKey: normalizePrivateKey(
      process.env.OTELBOT_SHARED_WORKFLOWS_PRIVATE_KEY,
      process.env.OTELBOT_SHARED_WORKFLOWS_PRIVATE_KEY_BASE64,
    ),
  };
  const missing = Object.entries(config)
    .filter(([, value]) => !value)
    .map(([key]) => key);
  if (missing.length > 0) {
    throw dispatchError(
      500,
      "missing required configuration",
      `missing dispatcher configuration: ${missing.join(", ")}`,
    );
  }
  return config;
}

export async function dispatchQueueDrain(
  dispatcherGeneration,
  lane = "live",
  config = loadDispatcherConfig(),
) {
  if (!Number.isInteger(dispatcherGeneration) || dispatcherGeneration < 1) {
    throw new Error("dispatcherGeneration must be a positive integer");
  }
  lane = validateQueueLane(lane);
  const actions = await createGitHubActionsClient(config);
  const response = await actions.dispatchWorkflow(
    DRAIN_WORKFLOW_ID,
    { dispatcher_generation: String(dispatcherGeneration), queue_lane: lane },
  );
  const event = { event: "dashboard_queue_dispatch", lane, generation: dispatcherGeneration };
  let runId;
  // Missing diagnostics must not release the lease for an accepted dispatch.
  try {
    if (response.status !== 204) {
      runId = (await response.json())?.workflow_run_id;
    }
  } catch {
    console.warn(JSON.stringify({ ...event, status: response.status, warning: "unreadable_response" }));
    return;
  }
  if (!Number.isSafeInteger(runId) || runId < 1) {
    console.warn(JSON.stringify({ ...event, status: response.status, warning: "missing_run_id" }));
    return;
  }
  console.log(JSON.stringify({ ...event, runId }));
}

export async function createGitHubActionsClient(
  config = loadDispatcherConfig(),
) {
  const appJwt = createAppJwt(config);
  const installation = await githubJson(
    `${GITHUB_API_ROOT}/installation`,
    appJwt,
  );
  if (!installation || !installation.id) {
    throw dispatchError(
      502,
      "GitHub installation lookup failed",
      "GitHub installation response did not include an id",
    );
  }
  const installationToken = await githubJson(
    `https://api.github.com/app/installations/${installation.id}/access_tokens`,
    appJwt,
    { method: "POST" },
  );
  if (!installationToken || !installationToken.token) {
    throw dispatchError(
      502,
      "GitHub token request failed",
      "GitHub installation token response did not include a token",
    );
  }

  const token = installationToken.token;
  return {
    async dispatchWorkflow(workflowId, inputs) {
      return githubFetch(
        `${GITHUB_API_ROOT}/actions/workflows/${encodeURIComponent(workflowId)}/dispatches`,
        token,
        {
          method: "POST",
          headers: { "x-github-api-version": GITHUB_DISPATCH_API_VERSION },
          body: JSON.stringify({
            ref: WORKFLOW_REF,
            inputs,
          }),
        },
      );
    },
    async listWorkflowRuns(workflowId, { event, statuses } = {}) {
      const statusFilters = Array.isArray(statuses) && statuses.length > 0
        ? statuses
        : [undefined];
      const results = await Promise.all(statusFilters.map(async (status) => {
        const runs = [];
        for (let page = 1;; page += 1) {
          const url = new URL(
            `${GITHUB_API_ROOT}/actions/workflows/${encodeURIComponent(workflowId)}/runs`,
          );
          url.searchParams.set("per_page", "100");
          url.searchParams.set("page", String(page));
          if (event) {
            url.searchParams.set("event", event);
          }
          if (status) {
            url.searchParams.set("status", status);
          }
          const result = await githubJson(url.toString(), token);
          if (!Array.isArray(result?.workflow_runs)) {
            throw dispatchError(
              502,
              "GitHub workflow runs lookup failed",
              "GitHub workflow runs response did not include a workflow_runs array",
            );
          }
          runs.push(...result.workflow_runs);
          if (result.workflow_runs.length < 100) {
            break;
          }
        }
        return runs;
      }));
      return [
        ...new Map(
          results.flat().map((run) => [run.id, run]),
        ).values(),
      ];
    },
    async listRunJobs(runId) {
      const jobs = [];
      let totalCount;
      for (let page = 1;; page += 1) {
        const result = await githubJson(
          `${GITHUB_API_ROOT}/actions/runs/${runId}/jobs?filter=latest&per_page=100&page=${page}`,
          token,
        );
        if (
          !Array.isArray(result?.jobs) ||
          !Number.isSafeInteger(result.total_count) ||
          result.total_count < 0
        ) {
          throw dispatchError(
            502,
            "GitHub workflow jobs lookup failed",
            "GitHub workflow jobs response did not include jobs and total_count",
          );
        }
        totalCount ??= result.total_count;
        if (
          result.total_count !== totalCount ||
          jobs.length + result.jobs.length > totalCount ||
          (jobs.length + result.jobs.length < totalCount && result.jobs.length < 100)
        ) {
          throw dispatchError(
            502,
            "GitHub workflow jobs lookup failed",
            "GitHub workflow jobs changed or were incomplete during pagination",
          );
        }
        jobs.push(...result.jobs);
        if (jobs.length === totalCount) {
          return jobs;
        }
      }
    },
    async getWorkflowRun(runId) {
      return githubJson(
        `${GITHUB_API_ROOT}/actions/runs/${runId}`,
        token,
      );
    },
    async forceCancelWorkflowRun(runId) {
      await githubFetch(
        `${GITHUB_API_ROOT}/actions/runs/${runId}/force-cancel`,
        token,
        { method: "POST" },
      );
    },
  };
}

async function githubJson(url, token, options = {}) {
  const response = await githubFetch(url, token, options);
  if (response.status === 204) {
    return null;
  }
  return response.json();
}

async function githubFetch(url, token, options = {}) {
  const response = await fetch(url, {
    ...options,
    headers: {
      accept: "application/vnd.github+json",
      "content-type": "application/json",
      "user-agent": "pull-request-dashboard-webhook",
      "x-github-api-version": GITHUB_API_VERSION,
      authorization: `Bearer ${token}`,
      ...(options.headers || {}),
    },
  });
  if (!response.ok) {
    const body = await response.text();
    const error = dispatchError(
      502,
      "GitHub API request failed",
      `GitHub API request failed: ${response.status} ${response.statusText}: ${body}`,
    );
    error.githubStatusCode = response.status;
    throw error;
  }
  return response;
}

function createAppJwt(config) {
  const now = Math.floor(Date.now() / 1000);
  const header = base64UrlJson({ alg: "RS256", typ: "JWT" });
  const payload = base64UrlJson({
    iat: now - 60,
    exp: now + 10 * 60,
    iss: config.clientId,
  });
  const signature = crypto.sign(
    "RSA-SHA256",
    Buffer.from(`${header}.${payload}`),
    config.privateKey,
  );
  return `${header}.${payload}.${signature.toString("base64url")}`;
}

function base64UrlJson(value) {
  return Buffer.from(JSON.stringify(value)).toString("base64url");
}

function normalizePrivateKey(value, base64Value) {
  const rawValue = base64Value
    ? Buffer.from(base64Value, "base64").toString("utf8")
    : value;
  if (!rawValue) {
    return "";
  }
  // The key travels either as a base64 blob or as a single-line environment
  // value, so surrounding quotes and escaped newlines both have to survive the
  // round trip.
  return rawValue.trim().replace(/^['"]|['"]$/g, "").replace(/\\n/g, "\n");
}

function dispatchError(statusCode, publicMessage, message) {
  const error = new Error(message);
  error.statusCode = statusCode;
  error.publicMessage = publicMessage;
  return error;
}
