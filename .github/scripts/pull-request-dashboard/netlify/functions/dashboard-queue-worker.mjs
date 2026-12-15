import repositories from "../../repositories.json" with { type: "json" };
import { DashboardQueue, queueItemLane, queueLane } from "../lib/dashboard-queue.mjs";
import { executionMode } from "../lib/execution-mode.mjs";
import { dispatchQueueDrain } from "../lib/github-dispatch.mjs";
import {
  ENQUEUE_WORKFLOW_REFS,
  EXPECTED_WORKFLOW_REF,
  MONITOR_WORKFLOW_REF,
  verifyGitHubOidcRequest,
} from "../lib/github-oidc.mjs";

const MAX_REQUEST_BYTES = 64 * 1024;
const ACKNOWLEDGMENT_OUTCOMES = new Set(["success", "retry", "dead", "continue", "requeue"]);
const REPOSITORIES = new Set(repositories.map((entry) => entry.name));

export default async (request) => {
  try {
    return await handleQueueWorkerRequest(request);
  } catch (error) {
    console.error(error);
    return Response.json(
      { error: error.publicMessage || "internal server error" },
      { status: error.statusCode || 500 },
    );
  }
};

export async function handleQueueWorkerRequest(
  request,
  {
    queue,
    createQueue = (lane) => new DashboardQueue({ lane }),
    verifyRequest = verifyGitHubOidcRequest,
    dispatchDrain = dispatchQueueDrain,
  } = {},
) {
  if (request.method !== "POST") {
    return Response.json({ error: "method not allowed" }, { status: 405 });
  }
  const identity = await verifyRequest(request, {
    workflowRef: [EXPECTED_WORKFLOW_REF, ...ENQUEUE_WORKFLOW_REFS, MONITOR_WORKFLOW_REF],
  });
  const body = await readJsonBody(request);
  const action = body.action;
  const monitoring = identity.workflow_ref === MONITOR_WORKFLOW_REF;
  if (monitoring && action !== "stats") {
    throw requestError(403, "the monitor is only authorized to read queue stats");
  }
  if (!["enqueue", "status", "stats"].includes(action)) {
    await verifyRequest(request, { workflowRef: EXPECTED_WORKFLOW_REF });
  }
  if (action === "enqueue" && !["refresh", "backfill", "reminders"].includes(body.kind || "refresh")) {
    throw requestError(400, "queue item kind is invalid");
  }
  const expectedLane = action === "enqueue" ? queueLane(body.kind || "refresh")
    : ["status", "acknowledge"].includes(action)
      ? queueItemLane(nonEmptyString(body.itemKey, "itemKey", 500))
      : null;
  const lane = body.lane || expectedLane || "live";
  if (!["live", "maintenance"].includes(lane) || (expectedLane && expectedLane !== lane)) {
    throw requestError(400, "queue lane does not match the requested work");
  }
  queue ||= createQueue(lane);
  const mode = executionMode();
  switch (action) {
    case "enqueue": {
      const repository = nonEmptyString(body.repository, "repository", 100);
      if (!REPOSITORIES.has(repository)) {
        throw requestError(400, "repository is not configured");
      }
      const queued = await queue.enqueue({
        repository,
        prNumber: optionalPositiveInteger(body.prNumber, "prNumber"),
        headSha: body.headSha || "",
        kind: body.kind || "refresh",
        triggerEvent: body.triggerEvent || "workflow_dispatch",
      });
      const dispatcher = mode === "owned" ? await queue.requestDispatcher() : { acquired: false };
      if (dispatcher.acquired) {
        try {
          await dispatchDrain(dispatcher.generation, lane);
        } catch (error) {
          await queue.releaseRequestedDispatcher({
            generation: dispatcher.generation,
            requestOwner: dispatcher.requestOwner,
          });
          throw error;
        }
      }
      return jsonResponse({ accepted: true, completed: false, ...queued, dispatcher });
    }
    case "status":
      return jsonResponse(await queue.itemStatus({
        itemKey: nonEmptyString(body.itemKey, "itemKey", 500),
        generation: positiveInteger(body.generation, "generation"),
        requestId: nonEmptyString(body.requestId, "requestId", 100),
      }));
    case "activate":
      if (mode === "paused") {
        return jsonResponse({ activated: false });
      }
      return jsonResponse({
        activated: await queue.activateDispatcher({
          generation: positiveInteger(body.generation, "generation"),
          workerId: workerId(body.workerId),
        }),
      });
    case "claim":
      if (mode === "paused") {
        throw requestError(409, "queue-owned execution is paused");
      }
      return jsonResponse({
        claims: await queue.claimWave({
          generation: positiveInteger(body.generation, "generation"),
          workerId: workerId(body.workerId),
          limit: optionalPositiveInteger(body.limit, "limit") || 4,
          excludeItemKeys: optionalStringArray(
            body.excludeItemKeys,
            "excludeItemKeys",
            1000,
            500,
          ),
          ...(body.excludeRepositories == null ? {} : {
            excludeRepositories: optionalStringArray(
              body.excludeRepositories,
              "excludeRepositories",
              100,
              100,
            ),
          }),
          ...(body.maxRepositories == null ? {} : {
            maxRepositories: boundedPositiveInteger(body.maxRepositories, "maxRepositories", 100),
          }),
        }),
      });
    case "heartbeat":
      return jsonResponse(await queue.heartbeat({
        generation: positiveInteger(body.generation, "generation"),
        workerId: workerId(body.workerId),
      }));
    case "acquire-delivery":
    case "release-delivery": {
      const repository = nonEmptyString(body.repository, "repository", 100);
      if (!REPOSITORIES.has(repository)) {
        throw requestError(400, "repository is not configured");
      }
      const lease = {
        repository,
        generation: positiveInteger(body.generation, "generation"),
        workerId: workerId(body.workerId),
      };
      return jsonResponse(action === "acquire-delivery"
        ? await queue.acquireDeliveryLease(lease)
        : await queue.releaseDeliveryLease({
          ...lease,
          leaseGeneration: positiveInteger(body.leaseGeneration, "leaseGeneration"),
        }));
    }
    case "acknowledge":
      return jsonResponse(await queue.acknowledge({
        generation: positiveInteger(body.generation, "generation"),
        itemKey: nonEmptyString(body.itemKey, "itemKey", 500),
        claimGeneration: positiveInteger(
          body.claimGeneration,
          "claimGeneration",
        ),
        workerId: workerId(body.workerId),
        outcome: acknowledgmentOutcome(body.outcome),
        ...(body.continueStatusComments === undefined
          ? {}
          : { continueStatusComments: body.continueStatusComments }),
        error: typeof body.error === "string" ? body.error : "",
        retryAfterMs: optionalNonNegativeInteger(
          body.retryAfterMs,
          "retryAfterMs",
        ) || 0,
        operationId: body.operationId === undefined
          ? ""
          : nonEmptyString(body.operationId, "operationId", 200),
      }));
    case "finish": {
      const finish = {
        generation: positiveInteger(body.generation, "generation"),
        workerId: workerId(body.workerId),
      };
      const result = await queue.finishDispatcher(
        mode === "paused" ? { ...finish, requestSuccessor: false } : finish,
      );
      const dispatch = result.requested && mode !== "paused"
        ? await queue.claimFinishDispatch(finish)
        : "completed";
      if (dispatch === "in_progress" || dispatch === "unavailable") {
        return Response.json(
          { error: "successor dispatch is not yet confirmed" },
          { status: 503 },
        );
      }
      if (dispatch === "claimed") {
        try {
          await dispatchDrain(result.generation, lane);
        } catch (error) {
          if (error.statusCode) {
            await queue.failFinishDispatchWithRelease(finish, {
              generation: result.generation,
              requestOwner: result.requestOwner,
            });
          }
          throw error;
        }
        await queue.completeFinishDispatch(finish);
      }
      return jsonResponse(result);
    }
    case "stats":
      return jsonResponse(monitoring
        ? { ...await queue.stats({ health: true }), executionMode: mode }
        : await queue.stats());
    default:
      return Response.json({ error: "unsupported action" }, { status: 400 });
  }
}

async function readJsonBody(request) {
  const text = await request.text();
  if (Buffer.byteLength(text, "utf8") > MAX_REQUEST_BYTES) {
    throw requestError(413, "request body is too large");
  }
  try {
    const body = JSON.parse(text);
    if (!body || typeof body !== "object" || Array.isArray(body)) {
      throw requestError(400, "request body must be a JSON object");
    }
    return body;
  } catch (error) {
    if (error.statusCode) {
      throw error;
    }
    throw requestError(400, `invalid JSON body: ${error.message}`);
  }
}

function workerId(value) {
  return nonEmptyString(value, "workerId", 200);
}

function acknowledgmentOutcome(value) {
  if (!ACKNOWLEDGMENT_OUTCOMES.has(value)) {
    throw requestError(400, "outcome must be one of: success, retry, dead, continue, requeue");
  }
  return value;
}

function positiveInteger(value, name) {
  if (!Number.isInteger(value) || value < 1) {
    throw requestError(400, `${name} must be a positive integer`);
  }
  return value;
}

function boundedPositiveInteger(value, name, maximum) {
  if (!Number.isInteger(value) || value < 1 || value > maximum) {
    throw requestError(400, `${name} must be an integer between 1 and ${maximum}`);
  }
  return value;
}

function optionalPositiveInteger(value, name) {
  if (value === undefined || value === null) {
    return null;
  }
  return positiveInteger(value, name);
}

function optionalNonNegativeInteger(value, name) {
  if (value === undefined || value === null) {
    return null;
  }
  if (!Number.isInteger(value) || value < 0) {
    throw requestError(400, `${name} must be a non-negative integer`);
  }
  return value;
}

function optionalStringArray(value, name, maxItems, maxLength) {
  if (value === undefined || value === null) {
    return [];
  }
  if (
    !Array.isArray(value) ||
    value.length > maxItems ||
    value.some((item) => (
      typeof item !== "string" ||
      item.length < 1 ||
      item.length > maxLength
    ))
  ) {
    throw requestError(
      400,
      `${name} must contain at most ${maxItems} non-empty strings no longer than ${maxLength} characters`,
    );
  }
  return value;
}

function nonEmptyString(value, name, maxLength) {
  if (
    typeof value !== "string" ||
    value.length < 1 ||
    value.length > maxLength
  ) {
    throw requestError(
      400,
      `${name} must be a non-empty string no longer than ${maxLength} characters`,
    );
  }
  return value;
}

function jsonResponse(body) {
  return Response.json(body, { status: 200 });
}

function requestError(statusCode, message) {
  const error = new Error(message);
  error.statusCode = statusCode;
  error.publicMessage = message;
  return error;
}
