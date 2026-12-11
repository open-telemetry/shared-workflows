import crypto from "node:crypto";

import { getStore } from "@netlify/blobs";

export const QUEUE_STORE_NAME = "pr-dashboard-queue";
export const DEFAULT_SHARD_COUNT = 64;
export const DEFAULT_ITEM_LEASE_MS = 15 * 60 * 1000;
export const DEFAULT_DISPATCHER_REQUEST_LEASE_MS = 60 * 60 * 1000;
export const DEFAULT_DISPATCHER_ACTIVE_LEASE_MS = 15 * 60 * 1000;
export const DEFAULT_CAS_ATTEMPTS = 8;
// An item whose worker dies before it can acknowledge is recovered instead of
// acknowledged, so recovery needs its own ceiling to stop a poison item from
// re-dispatching a drain forever.
export const DEFAULT_MAX_RECOVERY_ATTEMPTS = 5;
export const DEFAULT_ACKNOWLEDGMENT_RECEIPT_LIMIT = 100;
export const DEFAULT_FINISH_RECEIPT_LIMIT = 20;
// Every full scan touches each shard once, so the round trips have to overlap
// to stay inside the Netlify function execution budget.
export const DEFAULT_SHARD_CONCURRENCY = 8;

const SCHEMA_VERSION = 1;
const DISPATCHER_KEY = "dispatcher";
const DELIVERY_LEASES_KEY = "delivery-leases";
const REPOSITORY_PATTERN = /^[A-Za-z0-9_.-]+$/;
const SHA_PATTERN = /^[0-9a-f]{40}$/;

export function queueLane(kind = "refresh") {
  if (kind === "refresh") return "live";
  if (kind === "backfill" || kind === "reminders") return "maintenance";
  throw new Error("queue item kind is invalid");
}

export function validateQueueLane(lane) {
  if (!["live", "maintenance"].includes(lane)) {
    throw new Error("queue lane must be live or maintenance");
  }
  return lane;
}

export function queueItemLane(itemKey) {
  if (typeof itemKey !== "string" || !itemKey) {
    throw new Error("queue item key must be a non-empty string");
  }
  return itemKey.endsWith("#backfill") || itemKey.endsWith("#reminders") ? "maintenance" : "live";
}

export function openQueueStore(name = QUEUE_STORE_NAME) {
  const store = getStore({
    name,
    consistency: "strong",
  });
  return {
    async get(key) {
      const entry = await store.getWithMetadata(key, {
        consistency: "strong",
        type: "json",
      });
      if (entry === null) {
        return null;
      }
      return {
        etag: entry.etag,
        value: entry.data,
      };
    },
    async set(key, value, condition) {
      return store.setJSON(key, value, condition);
    },
  };
}

export function queueItemKey({ repository, prNumber, headSha, kind = "refresh" }) {
  validateRepository(repository);
  if (kind === "backfill" || kind === "reminders") {
    if (prNumber || headSha) {
      throw new Error(`${kind} work must not identify a PR or head SHA`);
    }
    return `${repository}#${kind}`;
  }
  if (kind !== "refresh") {
    throw new Error("queue item kind is invalid");
  }
  const hasPrNumber = Number.isInteger(prNumber) && prNumber > 0;
  const hasHeadSha = typeof headSha === "string" && headSha.length > 0;
  if (hasPrNumber === hasHeadSha) {
    throw new Error("queue item requires exactly one of prNumber or headSha");
  }
  if (hasHeadSha && !SHA_PATTERN.test(headSha)) {
    throw new Error("queue item headSha must be a 40-character lowercase hexadecimal SHA");
  }
  return hasPrNumber
    ? `${repository}#pr:${prNumber}`
    : `${repository}#head:${headSha}`;
}

export function queueShardKey(itemKey, shardCount = DEFAULT_SHARD_COUNT) {
  if (!Number.isInteger(shardCount) || shardCount < 1 || shardCount > 256) {
    throw new Error("shardCount must be an integer between 1 and 256");
  }
  const digest = crypto.createHash("sha256").update(itemKey).digest();
  const shard = digest.readUInt32BE(0) % shardCount;
  const width = Math.max(2, Math.ceil(Math.log2(shardCount) / 4));
  return `shards/${shard.toString(16).padStart(width, "0")}`;
}

export class DashboardQueue {
  constructor({
    store = openQueueStore(),
    lane = "live",
    now = () => Date.now(),
    randomId = () => crypto.randomUUID(),
    shardCount = DEFAULT_SHARD_COUNT,
    itemLeaseMs = DEFAULT_ITEM_LEASE_MS,
    dispatcherRequestLeaseMs = DEFAULT_DISPATCHER_REQUEST_LEASE_MS,
    dispatcherActiveLeaseMs = DEFAULT_DISPATCHER_ACTIVE_LEASE_MS,
    casAttempts = DEFAULT_CAS_ATTEMPTS,
    maxRecoveryAttempts = DEFAULT_MAX_RECOVERY_ATTEMPTS,
    shardConcurrency = DEFAULT_SHARD_CONCURRENCY,
    acknowledgmentReceiptLimit = DEFAULT_ACKNOWLEDGMENT_RECEIPT_LIMIT,
    finishReceiptLimit = DEFAULT_FINISH_RECEIPT_LIMIT,
  } = {}) {
    this.store = store;
    this.lane = validateQueueLane(lane);
    this.dispatcherKey = lane === "live" ? DISPATCHER_KEY : "maintenance-dispatcher";
    this.now = now;
    this.randomId = randomId;
    this.shardCount = shardCount;
    this.itemLeaseMs = itemLeaseMs;
    this.dispatcherRequestLeaseMs = dispatcherRequestLeaseMs;
    this.dispatcherActiveLeaseMs = dispatcherActiveLeaseMs;
    this.casAttempts = casAttempts;
    this.maxRecoveryAttempts = maxRecoveryAttempts;
    this.shardConcurrency = shardConcurrency;
    this.acknowledgmentReceiptLimit = acknowledgmentReceiptLimit;
    this.finishReceiptLimit = finishReceiptLimit;
  }

  async enqueue({ repository, prNumber, headSha, triggerEvent, kind = "refresh" }) {
    if (queueLane(kind) !== this.lane) {
      throw new Error("queue item belongs to another lane");
    }
    const itemKey = queueItemKey({ repository, prNumber, headSha, kind });
    const shardKey = queueShardKey(itemKey, this.shardCount);
    const observedAt = this.#isoNow();
    const event = normalizeTriggerEvent(triggerEvent);
    const mutation = await this.#mutate(shardKey, emptyShard, (shard) => {
      validateShard(shard);
      const existing = shard.items[itemKey];
      if (!existing) {
        const completedGenerations = Object.values(shard.acknowledgments || {})
          .map((receipt) => JSON.parse(receipt.signature))
          .filter(([key]) => key === itemKey)
          .map(([, generation]) => generation);
        const deadGenerations = Object.entries(shard.deadLetters)
          .filter(([key]) => key.startsWith(`${itemKey}@`))
          .map(([, item]) => item.generation);
        const generation = Math.max(0, ...completedGenerations, ...deadGenerations) + 1;
        shard.items[itemKey] = {
          repository,
          requestId: this.randomId(),
          ...(kind !== "refresh" ? { kind } : {}),
          prNumber: prNumber || null,
          headSha: headSha || "",
          phase: "queued",
          generation,
          dirty: false,
          attempts: 0,
          notBefore: null,
          leaseOwner: null,
          leaseExpiresAt: null,
          claimedGeneration: null,
          firstSeenAt: observedAt,
          lastSeenAt: observedAt,
          triggerEvents: event ? [event] : [],
        };
        return {
          changed: true,
          result: { status: "queued", generation, requestId: shard.items[itemKey].requestId },
        };
      }
      validateItem(itemKey, existing);
      const assignedRequestId = !existing.requestId;
      existing.requestId ||= this.randomId();
      const supersedesContinuation = Boolean(existing.statusCommentQueuedAt);
      if (supersedesContinuation) {
        delete existing.statusCommentQueuedAt;
        if (existing.phase === "queued") {
          existing.notBefore = null;
          existing.attempts = 0;
          existing.lastError = "";
        }
      }
      if (existing.phase === "queued") {
        const events = mergeTriggerEvents(existing.triggerEvents, event);
        const changed = assignedRequestId || supersedesContinuation ||
          JSON.stringify(events) !== JSON.stringify(existing.triggerEvents);
        existing.triggerEvents = events;
        return {
          changed,
          result: { status: "coalesced", generation: existing.generation, requestId: existing.requestId },
        };
      }
      if (existing.phase === "inflight" && existing.dirty) {
        const events = mergeTriggerEvents(existing.triggerEvents, event);
        const changed = assignedRequestId || JSON.stringify(events) !== JSON.stringify(existing.triggerEvents);
        existing.triggerEvents = events;
        return {
          changed,
          result: { status: "coalesced", generation: existing.generation, requestId: existing.requestId },
        };
      }
      if (existing.phase !== "inflight") {
        throw new Error(`queue item ${itemKey} has unsupported phase ${existing.phase}`);
      }
      existing.dirty = true;
      existing.generation += 1;
      existing.lastSeenAt = observedAt;
      existing.triggerEvents = mergeTriggerEvents(existing.triggerEvents, event);
      return {
        changed: true,
        result: { status: "follow_up", generation: existing.generation, requestId: existing.requestId },
      };
    });
    return {
      ...mutation.result,
      itemKey,
      shardKey,
    };
  }

  async requestDispatcher(requestOwner = this.randomId(), { replayExisting = false } = {}) {
    const requestedAt = this.#isoNow();
    const expiresAt = this.#isoAfter(this.dispatcherRequestLeaseMs);
    const mutation = await this.#mutate(this.dispatcherKey, emptyDispatcher, (dispatcher) => {
      validateDispatcher(dispatcher);
      if (
        replayExisting &&
        dispatcher.phase === "requested" &&
        dispatcher.leaseOwner === requestOwner &&
        !isExpired(dispatcher.leaseExpiresAt, this.now())
      ) {
        return {
          changed: false,
          result: {
            acquired: true,
            generation: dispatcher.generation,
            phase: dispatcher.phase,
            requestOwner,
          },
        };
      }
      if (
        dispatcher.phase !== "idle" &&
        !isExpired(dispatcher.leaseExpiresAt, this.now())
      ) {
        return {
          changed: false,
          result: {
            acquired: false,
            generation: dispatcher.generation,
            phase: dispatcher.phase,
          },
        };
      }
      dispatcher.phase = "requested";
      dispatcher.generation += 1;
      dispatcher.leaseOwner = requestOwner;
      dispatcher.leaseExpiresAt = expiresAt;
      dispatcher.updatedAt = requestedAt;
      return {
        changed: true,
        result: {
          acquired: true,
          generation: dispatcher.generation,
          phase: dispatcher.phase,
          requestOwner,
        },
      };
    });
    return mutation.result;
  }

  async releaseRequestedDispatcher({ generation, requestOwner }) {
    const mutation = await this.#mutate(this.dispatcherKey, emptyDispatcher, (dispatcher) => {
      validateDispatcher(dispatcher);
      if (
        dispatcher.phase !== "requested" ||
        dispatcher.generation !== generation ||
        dispatcher.leaseOwner !== requestOwner
      ) {
        return { changed: false, result: false };
      }
      setDispatcherIdle(dispatcher, this.#isoNow());
      return { changed: true, result: true };
    });
    return mutation.result;
  }

  async activateDispatcher({ generation, workerId }) {
    validateWorkerId(workerId);
    const mutation = await this.#mutate(this.dispatcherKey, emptyDispatcher, (dispatcher) => {
      validateDispatcher(dispatcher);
      if (
        dispatcher.phase !== "requested" ||
        dispatcher.generation !== generation ||
        isExpired(dispatcher.leaseExpiresAt, this.now())
      ) {
        return { changed: false, result: false };
      }
      dispatcher.phase = "active";
      dispatcher.leaseOwner = workerId;
      dispatcher.leaseExpiresAt = this.#isoAfter(this.dispatcherActiveLeaseMs);
      dispatcher.updatedAt = this.#isoNow();
      return { changed: true, result: true };
    });
    return mutation.result;
  }

  async heartbeat({ generation, workerId }) {
    validateWorkerId(workerId);
    const dispatcher = await this.#mutate(this.dispatcherKey, emptyDispatcher, (state) => {
      validateDispatcher(state);
      if (
        state.phase !== "active" ||
        state.generation !== generation ||
        state.leaseOwner !== workerId ||
        isExpired(state.leaseExpiresAt, this.now())
      ) {
        return { changed: false, result: false };
      }
      state.leaseExpiresAt = this.#isoAfter(this.dispatcherActiveLeaseMs);
      state.updatedAt = this.#isoNow();
      return { changed: true, result: true };
    });
    if (!dispatcher.result) {
      return { dispatcher: false, items: 0 };
    }

    let itemCount = 0;
    const counts = await this.#mapShards(async (shardKey) => {
      const result = await this.#mutate(shardKey, emptyShard, (shard) => {
        validateShard(shard);
        let changed = false;
        let count = 0;
        for (const [itemKey, item] of Object.entries(shard.items)) {
          validateItem(itemKey, item);
          if (
            queueLane(item.kind) === this.lane &&
            item.phase === "inflight" && item.leaseOwner === workerId &&
            item.dispatcherGeneration === generation
          ) {
            if (isExpired(item.leaseExpiresAt, this.now())) {
              throw new Error(`queue item lease expired for ${itemKey}`);
            }
            item.leaseExpiresAt = this.#isoAfter(this.itemLeaseMs);
            changed = true;
            count += 1;
          }
        }
        return { changed, result: count };
      });
      return result.result;
    });
    for (const count of counts) {
      itemCount += count;
    }
    await this.#mutate(DELIVERY_LEASES_KEY, emptyDeliveryLeases, (state) => {
      validateDeliveryLeases(state);
      let changed = false;
      for (const lease of Object.values(state.leases)) {
        if (!this.#ownsDeliveryLease(lease, generation, workerId)) continue;
        if (isExpired(lease.leaseExpiresAt, this.now())) {
          throw new Error("repository delivery lease expired");
        }
        lease.leaseExpiresAt = this.#isoAfter(this.dispatcherActiveLeaseMs);
        changed = true;
      }
      return { changed };
    });
    return {
      dispatcher: true,
      items: itemCount,
      leaseDurationMs: Math.min(this.dispatcherActiveLeaseMs, this.itemLeaseMs),
    };
  }

  async claimWave({
    generation,
    workerId,
    limit = 4,
    excludeItemKeys = [],
    excludeRepositories = [],
    maxRepositories = null,
  }) {
    validateWorkerId(workerId);
    if (!Number.isInteger(limit) || limit < 1 || limit > 100) {
      throw new Error("claim limit must be an integer between 1 and 100");
    }
    if (
      maxRepositories !== null &&
      (!Number.isInteger(maxRepositories) || maxRepositories < 1 || maxRepositories > 100)
    ) {
      throw new Error("claim repository limit must be an integer between 1 and 100");
    }
    if (
      !Array.isArray(excludeRepositories) ||
      excludeRepositories.length > 100 ||
      excludeRepositories.some((repository) => (
        typeof repository !== "string" ||
        repository.length < 1 ||
        repository.length > 100
      ))
    ) {
      throw new Error("excluded repositories are invalid");
    }
    if (
      !Array.isArray(excludeItemKeys) ||
      excludeItemKeys.length > 1000 ||
      excludeItemKeys.some((itemKey) => (
        typeof itemKey !== "string" ||
        itemKey.length < 1 ||
        itemKey.length > 500
      ))
    ) {
      throw new Error("excluded item keys are invalid");
    }
    const excluded = new Set(excludeItemKeys);
    const excludedRepositories = new Set(excludeRepositories);
    const dispatcher = await this.#readDispatcher();
    if (
      dispatcher.phase !== "active" ||
      dispatcher.generation !== generation ||
      dispatcher.leaseOwner !== workerId ||
      isExpired(dispatcher.leaseExpiresAt, this.now())
    ) {
      throw new Error("worker does not own the active dispatcher");
    }

    const candidates = [];
    const perShard = await this.#mapShards(async (shardKey) => {
      const entry = await this.store.get(shardKey);
      if (!entry) {
        return [];
      }
      validateShard(entry.value);
      const found = [];
      for (const [itemKey, item] of Object.entries(entry.value.items)) {
        validateItem(itemKey, item);
        if (
          queueLane(item.kind) === this.lane &&
          item.phase === "queued" &&
          !excluded.has(itemKey) &&
          !excludedRepositories.has(item.repository) &&
          (!item.notBefore || Date.parse(item.notBefore) <= this.now())
        ) {
          found.push({
            itemKey,
            shardKey,
            repository: item.repository,
            readySince: item.statusCommentQueuedAt || item.firstSeenAt,
            continuation: Boolean(item.statusCommentQueuedAt),
          });
        }
      }
      return found;
    });
    for (const found of perShard) {
      candidates.push(...found);
    }
    candidates.sort((left, right) => (
      left.readySince.localeCompare(right.readySince) ||
      Number(left.continuation) - Number(right.continuation) ||
      left.itemKey.localeCompare(right.itemKey)
    ));

    const selectedByShard = new Map();
    const selectedRepositories = new Set();
    let selectedCount = 0;
    for (const candidate of candidates) {
      if (selectedCount >= limit) {
        break;
      }
      if (
        maxRepositories !== null &&
        !selectedRepositories.has(candidate.repository) &&
        selectedRepositories.size >= maxRepositories
      ) {
        continue;
      }
      selectedRepositories.add(candidate.repository);
      selectedCount += 1;
      const selected = selectedByShard.get(candidate.shardKey) || new Set();
      selected.add(candidate.itemKey);
      selectedByShard.set(candidate.shardKey, selected);
    }

    const claims = [];
    for (const [shardKey, selected] of selectedByShard) {
      const ownership = await this.assertDispatcher({ generation, workerId });
      const mutation = await this.#mutate(shardKey, emptyShard, (shard) => {
        if (isExpired(ownership.leaseExpiresAt, this.now())) {
          throw new Error("worker does not own the active dispatcher");
        }
        validateShard(shard);
        const claimed = [];
        for (const itemKey of selected) {
          const item = shard.items[itemKey];
          if (
            !item ||
            queueLane(item.kind) !== this.lane ||
            item.phase !== "queued" ||
            (item.notBefore && Date.parse(item.notBefore) > this.now())
          ) {
            continue;
          }
          item.phase = "inflight";
          item.dirty = false;
          item.leaseOwner = workerId;
          item.leaseExpiresAt = this.#isoAfter(this.itemLeaseMs);
          item.claimedGeneration = item.generation;
          item.dispatcherGeneration = generation;
          claimed.push({
            itemKey,
            shardKey,
            claimGeneration: item.claimedGeneration,
            repository: item.repository,
            ...(item.kind ? { kind: item.kind } : {}),
            ...(item.kind === "backfill"
              ? { statusCommentContinuation: Boolean(item.statusCommentQueuedAt) }
              : {}),
            prNumber: item.prNumber,
            headSha: item.headSha,
            triggerEvents: [...item.triggerEvents],
            attempts: item.attempts,
          });
        }
        return {
          changed: claimed.length > 0,
          result: claimed,
        };
      });
      claims.push(...mutation.result);
    }
    await this.assertDispatcher({ generation, workerId });
    return claims;
  }

  async acknowledge({
    generation,
    itemKey,
    claimGeneration,
    workerId,
    outcome,
    error = "",
    retryAfterMs = 0,
    operationId = "",
    continueStatusComments = false,
  }) {
    validateWorkerId(workerId);
    if (queueItemLane(itemKey) !== this.lane) {
      throw new Error("queue item belongs to another lane");
    }
    if (!["success", "retry", "dead", "continue", "requeue"].includes(outcome)) {
      throw new Error(`unsupported acknowledgment outcome ${outcome}`);
    }
    if (typeof continueStatusComments !== "boolean" ||
        (continueStatusComments && (outcome !== "continue" || !itemKey.endsWith("#backfill")))) {
      throw new Error("status comment continuation requires a backfill continuation");
    }
    const ownership = await this.assertDispatcher({ generation, workerId });
    const shardKey = queueShardKey(itemKey, this.shardCount);
    const receiptKey = operationId ? operationKey([operationId]) : "";
    const signature = JSON.stringify([
      itemKey,
      claimGeneration,
      workerId,
      outcome,
      error,
      retryAfterMs,
      ...(continueStatusComments ? [true] : []),
    ]);
    const mutation = await this.#mutate(shardKey, emptyShard, (shard) => {
      validateShard(shard);
      if (isExpired(ownership.leaseExpiresAt, this.now())) {
        throw new Error("worker does not own the active dispatcher");
      }
      const acknowledgments = shard.acknowledgments || {};
      const receipt = receiptKey ? acknowledgments[receiptKey] : null;
      if (receipt) {
        if (receipt.dispatcherGeneration !== generation) {
          throw new Error(`stale acknowledgment receipt for ${itemKey}`);
        }
        if (receipt.signature !== signature) {
          throw new Error(`conflicting acknowledgment retry for ${itemKey}`);
        }
        return { changed: false, result: receipt.result };
      }
      const item = shard.items[itemKey];
      if (!item) {
        throw new Error(`queue item ${itemKey} does not exist`);
      }
      validateItem(itemKey, item);
      if (
        item.phase !== "inflight" ||
        item.leaseOwner !== workerId ||
        item.claimedGeneration !== claimGeneration ||
        item.dispatcherGeneration !== generation ||
        isExpired(item.leaseExpiresAt, this.now())
      ) {
        throw new Error(`stale or unauthorized acknowledgment for ${itemKey}`);
      }
      if (outcome === "success" && !item.dirty && item.generation === claimGeneration) {
        delete shard.items[itemKey];
        const result = { status: "removed" };
        if (receiptKey) {
          recordAcknowledgment(
            shard,
            receiptKey,
            signature,
            result,
            this.#isoNow(),
            this.acknowledgmentReceiptLimit,
            generation,
            item.requestId,
          );
        }
        return { changed: true, result };
      }
      if (
        outcome === "dead" &&
        !item.dirty &&
        item.generation === claimGeneration
      ) {
        const deadKey = `${itemKey}@${item.generation}`;
        shard.deadLetters[deadKey] = {
          ...publicItem(item),
          error: normalizeError(error),
          failedAt: this.#isoNow(),
        };
        trimDeadLetters(shard.deadLetters);
        delete shard.items[itemKey];
        const result = { status: "dead", deadKey };
        if (receiptKey) {
          recordAcknowledgment(
            shard,
            receiptKey,
            signature,
            result,
            this.#isoNow(),
            this.acknowledgmentReceiptLimit,
            generation,
            item.requestId,
          );
        }
        return { changed: true, result };
      }

      const hasFollowUp = item.dirty || item.generation !== claimGeneration;
      if (outcome === "retry" || outcome === "dead") {
        recordItemFailure(item, this.#isoNow());
      } else if (outcome === "success" || outcome === "continue") {
        delete item.firstFailedAt;
        delete item.lastFailedAt;
      }
      if (continueStatusComments && !hasFollowUp) {
        item.statusCommentQueuedAt = this.#isoNow();
        item.generation += 1;
      } else if (hasFollowUp || outcome === "continue") {
        delete item.statusCommentQueuedAt;
      }
      item.phase = "queued";
      item.queuedAt = this.#isoNow();
      item.dirty = false;
      item.leaseOwner = null;
      item.leaseExpiresAt = null;
      item.claimedGeneration = null;
      delete item.dispatcherGeneration;
      item.attempts = outcome === "requeue" && !hasFollowUp
        ? item.attempts
        : outcome === "retry" && !hasFollowUp ? item.attempts + 1 : 0;
      item.notBefore = (outcome === "requeue" || (outcome === "retry" && !hasFollowUp)) && retryAfterMs > 0
        ? this.#isoAfter(retryAfterMs)
        : null;
      item.lastError = outcome === "retry"
        ? normalizeError(error)
        : outcome === "requeue" && !hasFollowUp ? item.lastError : "";
      const result = {
        status: outcome === "requeue"
          ? "requeued"
          : outcome === "retry" && !hasFollowUp
            ? "retry"
            : outcome === "continue" && !hasFollowUp ? "continued" : "follow_up",
        attempts: item.attempts,
      };
      if (receiptKey) {
        recordAcknowledgment(
          shard,
          receiptKey,
          signature,
          result,
          this.#isoNow(),
          this.acknowledgmentReceiptLimit,
          generation,
          item.requestId,
        );
      }
      return { changed: true, result };
    });
    if (receiptKey && !mutation.changed) {
      console.log(JSON.stringify({
        event: "dashboard_queue_acknowledgment_replayed",
        lane: this.lane,
        itemKey,
        claimGeneration,
        operationId,
        status: mutation.result.status,
      }));
    }
    return mutation.result;
  }

  async finishDispatcher({ generation, workerId, requestSuccessor = true }) {
    validateWorkerId(workerId);
    const receiptKey = operationKey([generation, workerId]);
    const released = await this.#mutate(this.dispatcherKey, emptyDispatcher, (dispatcher) => {
      validateDispatcher(dispatcher);
      const receipt = dispatcher.finishes?.[receiptKey];
      if (receipt) {
        if (receipt.dispatchState === "failed") {
          receipt.result = null;
          receipt.dispatchState = "none";
          receipt.completedAt = this.#isoNow();
          return { changed: true, result: receipt };
        }
        return { changed: false, result: receipt };
      }
      if (
        dispatcher.phase !== "active" ||
        dispatcher.generation !== generation ||
        dispatcher.leaseOwner !== workerId ||
        isExpired(dispatcher.leaseExpiresAt, this.now())
      ) {
        return { changed: false, result: false };
      }
      setDispatcherIdle(dispatcher, this.#isoNow());
      dispatcher.finishes ||= {};
      dispatcher.finishes[receiptKey] = {
        generation,
        workerId,
        result: null,
        dispatchState: "none",
        completedAt: this.#isoNow(),
      };
      trimReceipts(dispatcher.finishes, this.finishReceiptLimit);
      return { changed: true, result: dispatcher.finishes[receiptKey] };
    });
    if (!released.result) {
      throw new Error("worker does not own the active dispatcher");
    }
    if (released.result.result) {
      return released.result.result;
    }
    let result = { requested: false };
    if (requestSuccessor && await this.hasRunnableItems()) {
      const request = await this.requestDispatcher(
        `successor:${generation}:${workerId}`,
        { replayExisting: true },
      );
      result = {
        requested: request.acquired,
        generation: request.generation,
        requestOwner: request.requestOwner,
      };
    }
    const completed = await this.#mutate(this.dispatcherKey, emptyDispatcher, (dispatcher) => {
      validateDispatcher(dispatcher);
      const receipt = dispatcher.finishes?.[receiptKey];
      if (!receipt) {
        throw new Error("dispatcher finish receipt disappeared");
      }
      if (receipt.result) {
        return { changed: false, result: receipt.result };
      }
      receipt.result = result;
      receipt.dispatchState = result.requested ? "pending" : "none";
      receipt.completedAt = this.#isoNow();
      return { changed: true, result };
    });
    return completed.result;
  }

  async claimFinishDispatch({ generation, workerId }) {
    const receiptKey = operationKey([generation, workerId]);
    const mutation = await this.#mutate(this.dispatcherKey, emptyDispatcher, (dispatcher) => {
      validateDispatcher(dispatcher);
      const receipt = dispatcher.finishes?.[receiptKey];
      if (receipt?.dispatchState === "dispatched") {
        return { changed: false, result: "completed" };
      }
      if (receipt?.dispatchState === "dispatching") {
        return { changed: false, result: "in_progress" };
      }
      if (
        !receipt?.result?.requested ||
        receipt.dispatchState !== "pending" ||
        dispatcher.phase !== "requested" ||
        dispatcher.generation !== receipt.result.generation ||
        dispatcher.leaseOwner !== receipt.result.requestOwner ||
        isExpired(dispatcher.leaseExpiresAt, this.now())
      ) {
        return { changed: false, result: "unavailable" };
      }
      receipt.dispatchState = "dispatching";
      receipt.completedAt = this.#isoNow();
      return { changed: true, result: "claimed" };
    });
    return mutation.result;
  }

  async completeFinishDispatch({ generation, workerId }) {
    return this.#setFinishDispatchState(generation, workerId, "dispatching", "dispatched");
  }

  async failFinishDispatch({ generation, workerId }) {
    return this.#setFinishDispatchState(generation, workerId, "dispatching", "failed");
  }

  async failFinishDispatchWithRelease(
    { generation: finishGeneration, workerId },
    { generation: dispatchGeneration, requestOwner },
  ) {
    const receiptKey = operationKey([finishGeneration, workerId]);
    const mutation = await this.#mutate(this.dispatcherKey, emptyDispatcher, (dispatcher) => {
      validateDispatcher(dispatcher);
      const receipt = dispatcher.finishes?.[receiptKey];
      if (!receipt || receipt.dispatchState !== "dispatching") {
        return { changed: false, result: false };
      }
      if (
        dispatcher.phase === "requested" &&
        dispatcher.generation === dispatchGeneration &&
        dispatcher.leaseOwner === requestOwner
      ) {
        setDispatcherIdle(dispatcher, this.#isoNow());
      }
      receipt.dispatchState = "failed";
      receipt.completedAt = this.#isoNow();
      return { changed: true, result: true };
    });
    return mutation.result;
  }

  async hasRunnableItems() {
    const runnable = await this.#mapShards(async (shardKey) => {
      const entry = await this.store.get(shardKey);
      if (!entry) {
        return false;
      }
      validateShard(entry.value);
      return Object.values(entry.value.items).some(
        (item) => queueLane(item.kind) === this.lane && item.phase === "queued" &&
          (!item.notBefore || Date.parse(item.notBefore) <= this.now()),
      );
    });
    return runnable.some(Boolean);
  }

  async recoverExpiredLeases({
    requestSuccessor = true,
    redispatchRequested = false,
  } = {}) {
    let recoveredItems = 0;
    let abandonedItems = 0;
    const recoveries = await this.#mapShards(async (shardKey) => {
      const mutation = await this.#mutate(shardKey, emptyShard, (shard) => {
        validateShard(shard);
        let recovered = 0;
        let abandoned = 0;
        const items = [];
        for (const [itemKey, item] of Object.entries(shard.items)) {
          validateItem(itemKey, item);
          if (
            queueLane(item.kind) !== this.lane ||
            item.phase !== "inflight" ||
            !isExpired(item.leaseExpiresAt, this.now())
          ) {
            continue;
          }
          const recovery = {
            itemKey,
            claimGeneration: item.claimedGeneration,
            dispatcherGeneration: item.dispatcherGeneration,
            workerId: item.leaseOwner,
            status: "requeued",
          };
          items.push(recovery);
          const failedAt = this.#isoNow();
          recordItemFailure(item, failedAt);
          if (item.dirty) {
            item.attempts = 0;
          } else {
            item.attempts += 1;
          }
          if (!item.dirty && item.attempts >= this.maxRecoveryAttempts) {
            shard.deadLetters[`${itemKey}@${item.generation}`] = {
              ...publicItem(item),
              error: `queue item lease expired ${item.attempts} times without an acknowledgment`,
              failedAt,
            };
            trimDeadLetters(shard.deadLetters);
            delete shard.items[itemKey];
            abandoned += 1;
            recovery.status = "abandoned";
            continue;
          }
          item.phase = "queued";
          item.queuedAt = failedAt;
          item.dirty = false;
          item.leaseOwner = null;
          item.leaseExpiresAt = null;
          item.claimedGeneration = null;
          delete item.dispatcherGeneration;
          item.notBefore = null;
          recovered += 1;
        }
        return {
          changed: recovered + abandoned > 0,
          result: { recovered, abandoned, items },
        };
      });
      for (const item of mutation.result.items) {
        console.log(JSON.stringify({
          event: "dashboard_queue_item_recovery",
          lane: this.lane,
          ...item,
        }));
      }
      return mutation.result;
    });
    for (const { recovered, abandoned } of recoveries) {
      recoveredItems += recovered;
      abandonedItems += abandoned;
    }

    const dispatcher = await this.#mutate(this.dispatcherKey, emptyDispatcher, (state) => {
      validateDispatcher(state);
      if (state.phase === "idle" || !isExpired(state.leaseExpiresAt, this.now())) {
        return { changed: false, result: false };
      }
      setDispatcherIdle(state, this.#isoNow());
      return { changed: true, result: true };
    });
    let request = { acquired: false };
    if (requestSuccessor && await this.hasRunnableItems()) {
      const current = await this.#readDispatcher();
      if (
        redispatchRequested &&
        current.phase === "requested" &&
        !isExpired(current.leaseExpiresAt, this.now()) &&
        Date.parse(current.updatedAt) <= this.now() - DEFAULT_DISPATCHER_ACTIVE_LEASE_MS
      ) {
        // Replaying the generation grants no ownership. Whichever run gets a
        // runner first must still win activation before it can claim work.
        request = {
          acquired: true,
          generation: current.generation,
          requestOwner: current.leaseOwner,
          replayed: true,
        };
      } else {
        request = await this.requestDispatcher("lease-recovery");
      }
    }
    return {
      recoveredItems,
      abandonedItems,
      recoveredDispatcher: dispatcher.result,
      requested: request.acquired,
      generation: request.generation,
      requestOwner: request.requestOwner,
      ...(request.replayed ? { replayed: true } : {}),
    };
  }

  async stats({ health = false } = {}) {
    const now = this.now();
    const streakThresholdMs = (this.lane === "live" ? 90 : 180) * 60_000;
    const counts = {
      queued: 0,
      inflight: 0,
      dirty: 0,
      deadLetters: 0,
      oldestQueuedAt: null,
      oldestUnfinishedAt: null,
      retries: 0,
      backfills: 0,
      reminderSweeps: 0,
    };
    const details = { deadLetterRecords: [], longFailures: [], oldestRunnableAt: null };
    const shardCounts = await this.#mapShards(async (shardKey) => {
      const entry = await this.store.get(shardKey);
      if (!entry) {
        return null;
      }
      validateShard(entry.value);
      const deadLetters = Object.entries(entry.value.deadLetters)
        .filter(([, item]) => queueLane(item.kind) === this.lane);
      if (health) {
        for (const [deadKey, item] of deadLetters) {
          details.deadLetterRecords.push({
            deadKey,
            requestId: item.requestId || null,
            failedAt: item.failedAt,
          });
        }
      }
      const shard = {
        queued: 0,
        inflight: 0,
        dirty: 0,
        deadLetters: deadLetters.length,
        oldestQueuedAt: null,
        oldestUnfinishedAt: null,
        retries: 0,
        backfills: 0,
        reminderSweeps: 0,
      };
      for (const [itemKey, item] of Object.entries(entry.value.items)) {
        validateItem(itemKey, item);
        if (queueLane(item.kind) !== this.lane) continue;
        shard[item.phase] += 1;
        shard.retries += item.attempts > 0 ? 1 : 0;
        shard.backfills += item.kind === "backfill" ? 1 : 0;
        shard.reminderSweeps += item.kind === "reminders" ? 1 : 0;
        if (health) {
          const lastFailure = Date.parse(item.lastFailedAt);
          if (lastFailure - Date.parse(item.firstFailedAt) >= streakThresholdMs &&
              now - lastFailure <= streakThresholdMs) {
            details.longFailures.push({
              itemKey, firstFailedAt: item.firstFailedAt, lastFailedAt: item.lastFailedAt,
            });
          }
          if (item.phase === "queued" && (!item.notBefore || Date.parse(item.notBefore) <= now)) {
            const queuedAt = item.queuedAt || item.firstSeenAt;
            const runnableSince = item.notBefore > queuedAt ? item.notBefore : queuedAt;
            if (!details.oldestRunnableAt || runnableSince < details.oldestRunnableAt) {
              details.oldestRunnableAt = runnableSince;
            }
          }
        }
        if (!shard.oldestUnfinishedAt || item.firstSeenAt < shard.oldestUnfinishedAt) {
          shard.oldestUnfinishedAt = item.firstSeenAt;
        }
        if (item.dirty) {
          shard.dirty += 1;
        }
        if (
          item.phase === "queued" &&
          (!shard.oldestQueuedAt || item.firstSeenAt < shard.oldestQueuedAt)
        ) {
          shard.oldestQueuedAt = item.firstSeenAt;
        }
      }
      return shard;
    });
    for (const shard of shardCounts) {
      if (!shard) {
        continue;
      }
      counts.queued += shard.queued;
      counts.inflight += shard.inflight;
      counts.dirty += shard.dirty;
      counts.deadLetters += shard.deadLetters;
      counts.retries += shard.retries;
      counts.backfills += shard.backfills;
      counts.reminderSweeps += shard.reminderSweeps;
      if (
        shard.oldestUnfinishedAt &&
        (!counts.oldestUnfinishedAt || shard.oldestUnfinishedAt < counts.oldestUnfinishedAt)
      ) {
        counts.oldestUnfinishedAt = shard.oldestUnfinishedAt;
      }
      if (
        shard.oldestQueuedAt &&
        (!counts.oldestQueuedAt || shard.oldestQueuedAt < counts.oldestQueuedAt)
      ) {
        counts.oldestQueuedAt = shard.oldestQueuedAt;
      }
    }
    const dispatcher = await this.#readDispatcher();
    return {
      ...counts,
      dispatcher,
      ...(health ? details : {}),
    };
  }

  async #readDispatcher() {
    const entry = await this.store.get(this.dispatcherKey);
    const dispatcher = entry ? entry.value : emptyDispatcher();
    validateDispatcher(dispatcher);
    return dispatcher;
  }

  async assertDispatcher({ generation, workerId }) {
    const dispatcher = await this.#readDispatcher();
    if (
      dispatcher.phase !== "active" ||
      dispatcher.generation !== generation ||
      dispatcher.leaseOwner !== workerId ||
      isExpired(dispatcher.leaseExpiresAt, this.now())
    ) {
      throw new Error("worker does not own the active dispatcher");
    }
    return dispatcher;
  }

  async acquireDeliveryLease({ repository, generation, workerId }) {
    validateRepository(repository);
    validateWorkerId(workerId);
    const ownership = await this.assertDispatcher({ generation, workerId });
    const mutation = await this.#mutate(DELIVERY_LEASES_KEY, emptyDeliveryLeases, (state) => {
      validateDeliveryLeases(state);
      if (isExpired(ownership.leaseExpiresAt, this.now())) {
        throw new Error("worker does not own the active dispatcher");
      }
      const lease = state.leases[repository];
      const owned = lease && this.#ownsDeliveryLease(lease, generation, workerId);
      if (lease?.workerId && !owned && !isExpired(lease.leaseExpiresAt, this.now())) {
        return { changed: false, result: { acquired: false } };
      }
      if (owned && isExpired(lease.leaseExpiresAt, this.now())) {
        throw new Error("repository delivery lease expired");
      }
      const leaseGeneration = owned ? lease.generation : (lease?.generation || 0) + 1;
      state.leases[repository] = {
        generation: leaseGeneration,
        dispatcherGeneration: generation,
        lane: this.lane,
        workerId,
        leaseExpiresAt: this.#isoAfter(this.dispatcherActiveLeaseMs),
      };
      return {
        changed: true,
        result: { acquired: true, leaseGeneration },
      };
    });
    return mutation.result;
  }

  async releaseDeliveryLease({ repository, generation, workerId, leaseGeneration }) {
    validateRepository(repository);
    validateWorkerId(workerId);
    const mutation = await this.#mutate(DELIVERY_LEASES_KEY, emptyDeliveryLeases, (state) => {
      validateDeliveryLeases(state);
      const lease = state.leases[repository];
      if (
        lease?.generation === leaseGeneration && lease.workerId === null &&
        lease.releasedBy === workerId && lease.lane === this.lane &&
        lease.dispatcherGeneration === generation
      ) {
        return { changed: false, result: { released: true } };
      }
      if (
        !lease || !this.#ownsDeliveryLease(lease, generation, workerId) ||
        lease.generation !== leaseGeneration || isExpired(lease.leaseExpiresAt, this.now())
      ) {
        return { changed: false, result: { released: false } };
      }
      lease.workerId = null;
      lease.releasedBy = workerId;
      lease.leaseExpiresAt = null;
      return { changed: true, result: { released: true } };
    });
    return mutation.result;
  }

  #ownsDeliveryLease(lease, generation, workerId) {
    return lease.lane === this.lane &&
      lease.dispatcherGeneration === generation && lease.workerId === workerId;
  }

  async itemStatus({ itemKey, generation, requestId }) {
    const entry = await this.store.get(queueShardKey(itemKey, this.shardCount));
    if (!entry) {
      return { status: "unknown", itemKey, generation, requestId };
    }
    const shard = entry.value;
    validateShard(shard);
    const item = shard.items[itemKey];
    if (item && item.requestId === requestId && item.generation >= generation) {
      validateItem(itemKey, item);
      return { status: item.phase, itemKey, ...publicItem(item), leaseExpiresAt: item.leaseExpiresAt };
    }
    const dead = Object.entries(shard.deadLetters).find(([key]) => (
      key.startsWith(`${itemKey}@`) && Number(key.split("@").at(-1)) >= generation &&
      shard.deadLetters[key].requestId === requestId
    ));
    if (dead) {
      return { status: "dead", itemKey, ...dead[1] };
    }
    const completed = Object.values(shard.acknowledgments || {}).find((receipt) => {
      const [key, claimed] = JSON.parse(receipt.signature);
      return key === itemKey && claimed >= generation && receipt.result.status === "removed" &&
        receipt.requestId === requestId && Boolean(requestId);
    });
    return {
      status: completed ? "completed" : "unknown",
      itemKey,
      generation,
      requestId,
      ...(completed ? { completedAt: completed.completedAt } : {}),
    };
  }

  async #setFinishDispatchState(generation, workerId, expected, next) {
    const receiptKey = operationKey([generation, workerId]);
    const mutation = await this.#mutate(this.dispatcherKey, emptyDispatcher, (dispatcher) => {
      validateDispatcher(dispatcher);
      const receipt = dispatcher.finishes?.[receiptKey];
      if (!receipt || receipt.dispatchState !== expected) {
        return { changed: false, result: false };
      }
      receipt.dispatchState = next;
      receipt.completedAt = this.#isoNow();
      return { changed: true, result: true };
    });
    return mutation.result;
  }

  async #mutate(key, emptyValue, mutator) {
    for (let attempt = 0; attempt < this.casAttempts; attempt += 1) {
      const entry = await this.store.get(key);
      const value = structuredClone(entry ? entry.value : emptyValue());
      const mutation = mutator(value);
      if (!mutation.changed) {
        return mutation;
      }
      const condition = entry
        ? { onlyIfMatch: requiredEtag(key, entry.etag) }
        : { onlyIfNew: true };
      const write = await this.store.set(key, value, condition);
      if (write.modified) {
        return mutation;
      }
      if (attempt + 1 < this.casAttempts) {
        await sleep(Math.min(5 * (attempt + 1), 25));
      }
    }
    throw new Error(`queue compare-and-swap retries exhausted for ${key}`);
  }

  #shardKeys() {
    return Array.from(
      { length: this.shardCount },
      (_, index) => {
        const width = Math.max(2, Math.ceil(Math.log2(this.shardCount) / 4));
        return `shards/${index.toString(16).padStart(width, "0")}`;
      },
    );
  }

  // Results stay in shard order so callers that sort or aggregate them see the
  // same answer regardless of how the round trips interleave.
  async #mapShards(handler) {
    const keys = this.#shardKeys();
    const results = new Array(keys.length);
    let next = 0;
    const lanes = Math.max(1, Math.min(this.shardConcurrency, keys.length));
    await Promise.all(Array.from({ length: lanes }, async () => {
      while (next < keys.length) {
        const index = next;
        next += 1;
        results[index] = await handler(keys[index]);
      }
    }));
    return results;
  }

  #isoNow() {
    return new Date(this.now()).toISOString();
  }

  #isoAfter(durationMs) {
    return new Date(this.now() + durationMs).toISOString();
  }
}

function emptyShard() {
  return {
    schema: SCHEMA_VERSION,
    items: {},
    deadLetters: {},
    acknowledgments: {},
  };
}

function emptyDispatcher() {
  return {
    schema: SCHEMA_VERSION,
    phase: "idle",
    generation: 0,
    leaseOwner: null,
    leaseExpiresAt: null,
    updatedAt: null,
    finishes: {},
  };
}

function emptyDeliveryLeases() {
  return { schema: SCHEMA_VERSION, leases: {} };
}

function validateDeliveryLeases(state) {
  if (!state || state.schema !== SCHEMA_VERSION || !isPlainObject(state.leases)) {
    throw new Error("repository delivery leases have an unsupported schema");
  }
  for (const [repository, lease] of Object.entries(state.leases)) {
    validateRepository(repository);
    if (
      !lease || !Number.isInteger(lease.generation) || lease.generation < 1 ||
      !Number.isInteger(lease.dispatcherGeneration) || lease.dispatcherGeneration < 1 ||
      !["live", "maintenance"].includes(lease.lane) ||
      (lease.workerId !== null && (
        typeof lease.workerId !== "string" || !lease.workerId ||
        !Number.isFinite(Date.parse(lease.leaseExpiresAt))
      ))
    ) {
      throw new Error("repository delivery lease has an invalid shape");
    }
  }
}

function validateRepository(repository) {
  if (typeof repository !== "string" || !REPOSITORY_PATTERN.test(repository)) {
    throw new Error("queue item repository is invalid");
  }
}

function validateWorkerId(workerId) {
  if (
    typeof workerId !== "string" ||
    workerId.length < 1 ||
    workerId.length > 200
  ) {
    throw new Error("workerId must be a non-empty string no longer than 200 characters");
  }
}

function validateShard(shard) {
  if (
    !shard ||
    shard.schema !== SCHEMA_VERSION ||
    !isPlainObject(shard.items) ||
    !isPlainObject(shard.deadLetters) ||
    (shard.acknowledgments !== undefined && !isPlainObject(shard.acknowledgments))
  ) {
    throw new Error("queue shard has an unsupported schema");
  }
}

function validateDispatcher(dispatcher) {
  if (
    !dispatcher ||
    dispatcher.schema !== SCHEMA_VERSION ||
    !["idle", "requested", "active"].includes(dispatcher.phase) ||
    !Number.isInteger(dispatcher.generation) ||
    dispatcher.generation < 0 ||
    (dispatcher.finishes !== undefined && !isPlainObject(dispatcher.finishes))
  ) {
    throw new Error("dispatcher has an unsupported schema");
  }
}

function validateItem(itemKey, item) {
  if (
    !item ||
    !["queued", "inflight"].includes(item.phase) ||
    !Number.isInteger(item.generation) ||
    item.generation < 1 ||
    typeof item.dirty !== "boolean" ||
    !Number.isInteger(item.attempts) ||
    item.attempts < 0 ||
    (item.statusCommentQueuedAt !== undefined &&
      (item.kind !== "backfill" || typeof item.statusCommentQueuedAt !== "string" ||
        !Number.isFinite(Date.parse(item.statusCommentQueuedAt))))
  ) {
    throw new Error(`queue item ${itemKey} has an unsupported schema`);
  }
  queueItemKey(item);
}

function normalizeTriggerEvent(triggerEvent) {
  if (!triggerEvent) {
    return "";
  }
  if (
    typeof triggerEvent !== "string" ||
    !/^[a-z_]{1,80}$/.test(triggerEvent)
  ) {
    throw new Error("triggerEvent is invalid");
  }
  return triggerEvent;
}

function mergeTriggerEvents(events, event) {
  const merged = new Set(Array.isArray(events) ? events : []);
  if (event) {
    merged.add(event);
  }
  return [...merged].sort().slice(-20);
}

function setDispatcherIdle(dispatcher, updatedAt) {
  dispatcher.phase = "idle";
  dispatcher.leaseOwner = null;
  dispatcher.leaseExpiresAt = null;
  dispatcher.updatedAt = updatedAt;
}

function isExpired(leaseExpiresAt, now) {
  return typeof leaseExpiresAt === "string" && Date.parse(leaseExpiresAt) <= now;
}

// A blank ETag makes `onlyIfMatch` a no-op condition, which turns a
// compare-and-swap into a blind overwrite of whatever another writer stored.
function requiredEtag(key, etag) {
  if (typeof etag !== "string" || etag.length === 0) {
    throw new Error(`queue entry ${key} was returned without an ETag`);
  }
  return etag;
}

function recordItemFailure(item, failedAt) {
  item.firstFailedAt ||= failedAt;
  item.lastFailedAt = failedAt;
}

function publicItem(item) {
  return {
    repository: item.repository,
    ...(item.requestId ? { requestId: item.requestId } : {}),
    ...(item.kind ? { kind: item.kind } : {}),
    prNumber: item.prNumber,
    headSha: item.headSha,
    generation: item.generation,
    attempts: item.attempts,
    firstSeenAt: item.firstSeenAt,
    lastSeenAt: item.lastSeenAt,
    triggerEvents: [...item.triggerEvents],
    ...(item.lastError ? { lastError: item.lastError } : {}),
  };
}

function trimDeadLetters(deadLetters, limit = 100) {
  const entries = Object.entries(deadLetters);
  if (entries.length <= limit) {
    return;
  }
  entries.sort((left, right) => left[1].failedAt.localeCompare(right[1].failedAt));
  for (const [key] of entries.slice(0, entries.length - limit)) {
    delete deadLetters[key];
  }
}

function recordAcknowledgment(
  shard,
  receiptKey,
  signature,
  result,
  completedAt,
  limit,
  dispatcherGeneration,
  requestId,
) {
  shard.acknowledgments ||= {};
  shard.acknowledgments[receiptKey] = {
    signature,
    result,
    completedAt,
    dispatcherGeneration,
    ...(requestId ? { requestId } : {}),
  };
  trimReceipts(shard.acknowledgments, limit);
}

function trimReceipts(receipts, limit) {
  const entries = Object.entries(receipts);
  if (entries.length <= limit) {
    return;
  }
  entries.sort((left, right) => left[1].completedAt.localeCompare(right[1].completedAt));
  for (const [key] of entries.slice(0, entries.length - limit)) {
    delete receipts[key];
  }
}

function operationKey(parts) {
  return crypto.createHash("sha256").update(JSON.stringify(parts)).digest("hex");
}

function normalizeError(error) {
  return String(error || "unspecified failure").slice(0, 1000);
}

function isPlainObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function sleep(durationMs) {
  return new Promise((resolve) => setTimeout(resolve, durationMs));
}
