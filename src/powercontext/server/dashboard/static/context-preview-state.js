/*
Copyright (c) 2026 OceanBase.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/
(() => {
  const MIN_BUDGET = 512;
  const MAX_BUDGET = 32768;
  const DEFAULT_BUDGET = 4096;
  const MAX_QUERY_LENGTH = 8192;
  const FAMILY_ORDER = ['memory', 'experience', 'profile', 'topic-memory'];
  const FAMILY_SET = new Set(FAMILY_ORDER);
  const UTF8_ENCODER = new TextEncoder();

  function utf8ByteLength(text) {
    if (typeof text !== 'string' || text.length === 0) return 0;
    return UTF8_ENCODER.encode(text).length;
  }

  function parseBudget(raw, minBytes = MIN_BUDGET, maxBytes = MAX_BUDGET) {
    const trimmed = String(raw ?? '').trim();
    if (!trimmed) {
      return {ok: false, value: null, errorCode: 'budget_required'};
    }
    if (!/^\d+$/.test(trimmed)) {
      return {ok: false, value: null, errorCode: 'budget_invalid'};
    }
    const parsed = Number(trimmed);
    if (!Number.isSafeInteger(parsed)) {
      return {ok: false, value: null, errorCode: 'budget_range'};
    }
    if (parsed < minBytes || parsed > maxBytes) {
      return {ok: false, value: null, errorCode: 'budget_range'};
    }
    return {ok: true, value: parsed, errorCode: null};
  }

  function canonicalizeFamilies(families) {
    const selected = new Set();
    for (const family of Array.isArray(families) ? families : []) {
      if (FAMILY_SET.has(family)) selected.add(family);
    }
    return FAMILY_ORDER.filter(family => selected.has(family));
  }

  function validateInputs(inputs, limits = {}) {
    const minBytes = limits.minBytes ?? MIN_BUDGET;
    const maxBytes = limits.maxBytes ?? MAX_BUDGET;
    const maxQueryLength = limits.maxQueryLength ?? MAX_QUERY_LENGTH;
    const errors = {};

    const query = typeof inputs.query === 'string' ? inputs.query : '';
    if (!query.trim()) {
      errors.query = 'query_required';
    } else if (query.length > maxQueryLength) {
      errors.query = 'query_too_long';
    }

    const rawFamilies = Array.isArray(inputs.families) ? inputs.families : [];
    const families = canonicalizeFamilies(rawFamilies);
    if (rawFamilies.length === 0) {
      errors.families = 'families_required';
    } else if (families.length !== new Set(rawFamilies).size) {
      errors.families = 'invalid_family';
    }

    const budget = parseBudget(inputs.budgetRaw, minBytes, maxBytes);
    if (!budget.ok) {
      errors.max_bytes = budget.errorCode;
    }

    const ok = Object.keys(errors).length === 0;
    return {
      ok,
      errors,
      payload: ok
        ? {
            scope_id: inputs.scopeId,
            query,
            families,
            max_bytes: budget.value,
          }
        : null,
    };
  }

  function snapshotSignature(inputs) {
    const families = canonicalizeFamilies(inputs.families);
    return JSON.stringify([
      String(inputs.scopeId ?? ''),
      String(inputs.query ?? ''),
      families,
      String(inputs.budgetRaw ?? '').trim(),
    ]);
  }

  function createRequestGuard() {
    let generation = 0;
    let inFlight = false;
    let controller = null;

    return {
      begin() {
        if (inFlight) return null;
        generation += 1;
        inFlight = true;
        controller = new AbortController();
        return {token: generation, signal: controller.signal};
      },
      isCurrent(token) {
        return token === generation && (!controller || !controller.signal.aborted);
      },
      isInFlight() {
        return inFlight;
      },
      finish(token) {
        if (token !== generation) return;
        inFlight = false;
        controller = null;
      },
      invalidate() {
        generation += 1;
        inFlight = false;
        if (controller) {
          controller.abort();
          controller = null;
        }
      },
    };
  }

  function classifyHttpOutcome({status, body, networkError, aborted}) {
    if (aborted) return {kind: 'aborted'};
    if (networkError) return {kind: 'service_failure', status: 0, code: 'network_error', requestId: null};

    const requestId = body && body.error ? body.error.request_id || null : null;
    const errorCode = body && body.error ? body.error.code || null : null;

    if (status === 401 || status === 403) {
      return {kind: 'denied', status, code: errorCode, requestId};
    }
    if (status === 404) {
      return {kind: 'not_found', status, code: errorCode, requestId};
    }
    if (status === 422) {
      const rawFields =
        body && body.error && body.error.fields && typeof body.error.fields === 'object' && !Array.isArray(body.error.fields)
          ? body.error.fields
          : null;
      if (rawFields && Object.keys(rawFields).length > 0) {
        return {kind: 'validation', status, code: errorCode || 'invalid_request', fields: rawFields, requestId};
      }
      return {kind: 'invalid_request', status, code: errorCode || 'invalid_request', requestId};
    }
    if (status >= 500 || status !== 200 || !body || typeof body !== 'object') {
      return {kind: 'service_failure', status, code: errorCode || 'service_unavailable', requestId};
    }
    if (
      (body.status !== 'ready' && body.status !== 'empty') ||
      (body.status === 'ready' && typeof body.content !== 'string') ||
      (body.status === 'empty' && body.content !== null)
    ) {
      return {kind: 'service_failure', status: 502, code: 'invalid_response', requestId: body.request_id || null};
    }
    return {kind: 'success', data: body};
  }

  window.PowerContextPreviewState = Object.freeze({
    MIN_BUDGET,
    MAX_BUDGET,
    DEFAULT_BUDGET,
    MAX_QUERY_LENGTH,
    FAMILY_ORDER,
    utf8ByteLength,
    parseBudget,
    canonicalizeFamilies,
    validateInputs,
    snapshotSignature,
    createRequestGuard,
    classifyHttpOutcome,
  });
})();
