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

'use strict';

function scopePickerOptions(component, signal, current, prepare, endpoint = '/dashboard/scope-options') {
  function showFailure(failed) {
    const failure = (component.closest('form') || component.closest('section'))?.querySelector('[data-scope-error]');
    if (failure) failure.hidden = !failed;
  }
  function url(query, cursor) {
    const params = new URLSearchParams({query, current});
    if (cursor) params.set('cursor', cursor);
    return endpoint + (endpoint.includes('?') ? '&' : '?') + params;
  }
  return {
    plugins: ['dropdown_input', 'virtual_scroll'],
    valueField: 'scope_id',
    labelField: 'display_title',
    searchField: ['title', 'display_title'],
    preload: true,
    loadThrottle: 300,
    maxOptions: null,
    firstUrl: query => url(query),
    async load(query, callback) {
      const next = this.getUrl(query);
      if (!next) return callback();
      let result;
      try {
        const response = await fetch(next, {credentials: 'same-origin', signal});
        if (!response.ok) throw new Error('Scope discovery failed');
        result = await response.json();
      } catch {
        if (!signal?.aborted) showFailure(true);
        this.setNextUrl(query, next);
        callback();
        return;
      }
      showFailure(false);
      this.setNextUrl(query, result.next_cursor ? url(query, result.next_cursor) : false);
      prepare.call(this, result);
      callback(result.items);
    },
    render: {
      loading_more: () => null,
      no_more_results: () => null,
      no_results: (data, escape) => `<div class="no-results">${escape(component.dataset.noResults)}</div>`,
    },
  };
}
