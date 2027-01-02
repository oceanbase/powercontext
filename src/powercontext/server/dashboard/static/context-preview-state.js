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
// Pure, DOM-free rules for the context preview page: input validation, staleness and HTTP outcome classification.
(() => {
  function validateInputs({scopeId, query, families, budgetRaw}, {min_bytes, max_bytes, max_query_length}) {
    const errors = {};
    if (!query.trim()) errors.query = 'query_required';
    else if (query.length > max_query_length) errors.query = 'query_too_long';
    if (families.length === 0) errors.families = 'families_required';
    const budget = budgetRaw.trim();
    const value = Number(budget);
    if (!budget) errors.max_bytes = 'budget_required';
    else if (!/^\d+$/.test(budget)) errors.max_bytes = 'budget_invalid';
    else if (value < min_bytes || value > max_bytes) errors.max_bytes = 'budget_range';
    const ok = Object.keys(errors).length === 0;
    return {ok, errors, payload: ok ? {scope_id: scopeId, query, families, max_bytes: value} : null};
  }

  function snapshotSignature({scopeId, query, families, budgetRaw}) {
    return JSON.stringify([scopeId, query, families, budgetRaw.trim()]);
  }

  function classifyHttpOutcome({status, body, networkError}) {
    if (networkError) return {kind: 'service_failure', status: 0, requestId: null};
    const error = body?.error || {};
    const base = {status, requestId: error.request_id || null};
    if (status === 401 || status === 403) return {kind: 'denied', ...base};
    if (status === 404) return {kind: 'not_found', ...base};
    if (status === 422) {
      const {fields} = error;
      const hasFields = fields && typeof fields === 'object' && !Array.isArray(fields) && Object.keys(fields).length;
      return hasFields ? {kind: 'validation', ...base, fields} : {kind: 'invalid_request', ...base};
    }
    if (status !== 200 || !body || typeof body !== 'object') return {kind: 'service_failure', ...base};
    const ready = body.status === 'ready' && typeof body.content === 'string';
    if (ready || (body.status === 'empty' && body.content === null)) return {kind: 'success', data: body};
    return {kind: 'service_failure', status: 502, requestId: body.request_id || null};
  }

  window.PowerContextPreviewState = Object.freeze({validateInputs, snapshotSignature, classifyHttpOutcome});
})();
