let state = { providers: [], models: [], logs: [], prompts: [] };
let currentTab = 'board';

async function fetchState() {
  try {
    const res = await fetch('/api/state');
    if (!res.ok) return;
    state = await res.json();
    renderModels();
    renderProviders();
    renderLogs();
    renderPrompts();
  } catch (e) {
    console.error('Ошибка обновления состояния:', e);
  }
}

function switchTab(tab) {
  currentTab = tab;
  ['board', 'providers', 'logs', 'memory', 'prompts'].forEach(t => {
    const viewEl = document.getElementById(`view-${t}`);
    if (viewEl) viewEl.classList.toggle('hidden', t !== tab);
    const btn = document.getElementById(`tab-${t}`);
    if (btn) {
      if (t === tab) {
        btn.className = 'px-4 py-2 rounded-lg text-sm font-medium bg-slate-800 text-white';
      } else {
        btn.className = 'px-4 py-2 rounded-lg text-sm font-medium text-slate-400 hover:text-white';
      }
    }
  });
  if (tab === 'memory') {
    loadMemoryGraph();
  }
  if (tab === 'prompts') {
    renderPrompts();
  }
  fetchState();
}

function renderModels() {
  const tbody = document.getElementById('models-tbody');
  const filter = document.getElementById('filter-tag').value;
  const provSelect = document.getElementById('filter-provider');
  const currentProv = provSelect ? provSelect.value : 'all';
  const onlyAvailable = document.getElementById('only-available').checked;
  const enabledProviderIds = new Set((state.providers || []).filter(p => p.enabled).map(p => String(p.id)));

  if (provSelect) {
    const listProviders = onlyAvailable ? state.providers.filter(p => enabledProviderIds.has(String(p.id))) : state.providers;
    provSelect.innerHTML = `<option value="all">Все провайдеры</option>` +
      listProviders.map(p => `<option value="${p.id}">${p.name}</option>`).join('');
    const exists = currentProv === 'all' || listProviders.some(p => String(p.id) === currentProv);
    provSelect.value = exists ? currentProv : 'all';
  }
  const selectedProv = provSelect ? provSelect.value : 'all';

  const archivedCount = state.models.filter(m => m.archived).length;
  document.getElementById('archive-counter').innerText =
    archivedCount > 0 ? `(в архиве: ${archivedCount})` : '';
    
  const clearBtn = document.getElementById('btn-clear-archive');
  if (clearBtn) {
    clearBtn.classList.toggle('hidden', archivedCount === 0);
    clearBtn.innerText = `Очистить архив (${archivedCount})`;
  }

  let filtered = state.models;
  if (onlyAvailable) {
    filtered = filtered.filter(m => !m.archived && enabledProviderIds.has(String(m.provider_id)));
  }
  if (selectedProv !== 'all') {
    filtered = filtered.filter(m => String(m.provider_id) === selectedProv);
  }
  if (filter === 'vision') filtered = filtered.filter(m => m.is_vision);
  if (filter === 'coding') filtered = filtered.filter(m => m.is_coding);
  if (filter === 'tools') filtered = filtered.filter(m => m.is_tools);
  if (filter === 'fast') filtered = filtered.filter(m => m.is_fast);
  if (filter === 'audio_in') filtered = filtered.filter(m => m.is_audio_in);
  if (filter === 'audio_out') filtered = filtered.filter(m => m.is_audio_out);
  if (filter === 'orchestrator') filtered = filtered.filter(m => m.is_orchestrator);

  if (!filtered.length) {
    tbody.innerHTML = `<tr><td colspan="9" class="p-6 text-center text-slate-500">
      Нет моделей по выбранному фильтру.
    </td></tr>`;
    return;
  }

  tbody.innerHTML = filtered.map(m => {
    const isArchived = !!m.archived;
    const active = !isArchived && m.enabled && m.provider_enabled;
    const statusDot = isArchived
      ? 'bg-rose-500'
      : !active
        ? 'bg-slate-600'
        : m.penalty >= 25
          ? 'bg-amber-400'
          : 'bg-emerald-400';

    const tagBtn = (field, label, val, isAudio = false) => `
      <button onclick="toggleTag(${m.id}, '${field}', ${val ? 0 : 1})"
        class="px-2 py-0.5 text-xs rounded border transition ${val ? (isAudio ? 'badge-on-audio' : 'badge-on') : 'badge-off'}">
        ${label}
      </button>`;

    const actionBtns = isArchived
      ? `<button onclick="unarchiveModel(${m.id})"
           class="px-2 py-1 text-xs rounded bg-emerald-700 hover:bg-emerald-600 text-white transition">
           Достать из архива
         </button>
         <button onclick="deleteModel(${m.id})"
           class="px-2 py-1 text-xs rounded bg-slate-800 hover:bg-rose-600 text-slate-400 hover:text-white transition">
           ✕
         </button>`
      : `<button onclick="probeModel(${m.id}, this)"
           class="px-2 py-1 text-xs rounded bg-slate-800 hover:bg-indigo-600 text-slate-200 transition">
           Тест
         </button>
         <button onclick="deleteModel(${m.id})"
           class="px-2 py-1 text-xs rounded bg-slate-800 hover:bg-rose-600 text-slate-400 hover:text-white transition">
           ✕
         </button>`;

    return `
      <tr class="${active ? '' : 'opacity-45'} hover:bg-slate-800/40">
        <td class="p-3">
          ${isArchived
            ? '<span class="text-[11px] text-rose-400 font-semibold">АРХИВ</span>'
            : `<input type="checkbox" ${m.enabled ? 'checked' : ''}
                 onchange="patchModel(${m.id}, {enabled: this.checked ? 1 : 0})"
                 class="rounded bg-slate-800 border-slate-600 cursor-pointer" />`
          }
        </td>
        <td class="p-3">
          <div class="flex items-center gap-2">
            <span class="w-2.5 h-2.5 rounded-full ${statusDot} shrink-0"></span>
            <div>
              <div class="flex items-center gap-1.5">
                <div class="font-medium text-white font-mono text-xs">${m.model_id}</div>
                <button onclick="patchModel(${m.id}, {is_primary: ${m.is_primary ? 0 : 1}})" title="Главная модель провайдера" style="color: ${m.is_primary ? '#fbbf24' : '#475569'}" class="text-sm leading-none transition hover:opacity-80">★</button>
              </div>
              <div class="text-xs text-slate-400">${m.provider_name}</div>
              ${isArchived && m.archive_reason
                ? `<div class="text-[11px] text-rose-400 mt-0.5">Причина архива: ${m.archive_reason}</div>`
                : m.last_error
                  ? `<div class="text-[11px] text-amber-400 mt-0.5">${m.last_error}</div>`
                  : ''
              }
            </div>
          </div>
        </td>
        <td class="p-3">
          <div class="flex flex-wrap items-center gap-1">
            ${tagBtn('is_vision', 'Vision', m.is_vision)}
            ${tagBtn('is_coding', 'Coding', m.is_coding)}
            ${tagBtn('is_tools', 'Tools', m.is_tools)}
            ${tagBtn('is_fast', 'Fast', m.is_fast)}
            ${tagBtn('is_audio_in', 'Audio In', m.is_audio_in, true)}
            ${tagBtn('is_audio_out', 'Audio Out', m.is_audio_out, true)}
            <button onclick="patchModel(${m.id}, {is_orchestrator: ${m.is_orchestrator ? 0 : 1}})" class="px-1.5 py-0.5 rounded text-[10px] font-medium border transition ${m.is_orchestrator ? 'bg-purple-600/30 text-purple-300 border-purple-500/60' : 'bg-slate-900 text-slate-500 border-slate-800 hover:border-slate-700'}">Orchestrator</button>
            ${m.is_orchestrator ? `
              <select onchange="patchModel(${m.id}, {prompt_id: this.value ? parseInt(this.value) : null})" class="bg-slate-900 border border-slate-700 rounded px-1.5 py-0.5 text-[10px] text-slate-200">
                <option value="">Авто-промпт</option>
                ${(state.prompts || []).filter(p => p.role_tag === 'orchestrator' && p.is_active).map(p => `
                  <option value="${p.id}" ${m.prompt_id === p.id ? 'selected' : ''}>${p.name}</option>
                `).join('')}
              </select>
            ` : ''}
          </div>
        </td>
        <td class="p-3"><input type="number" min="0" step="500" value="${m.max_input_tokens || 0}" onchange="patchModel(${m.id}, {max_input_tokens: parseInt(this.value) || 0})" title="0 = без лимита" class="w-20 bg-slate-900 border border-slate-700 rounded px-2 py-1 text-xs font-mono text-slate-200" /></td>
        <td class="p-3">
          <div class="flex items-center gap-1.5">
            <input type="range" min="1" max="10" value="${m.iq_score}"
              onchange="patchModel(${m.id}, {iq_score: parseInt(this.value)})"
              class="w-16 accent-indigo-500 cursor-pointer" />
            <span class="text-xs font-bold text-slate-200 w-4">${m.iq_score}</span>
          </div>
        </td>
        <td class="p-3 font-mono text-xs text-slate-300">${Math.round(m.avg_ttft_ms)} мс</td>
        <td class="p-3 font-mono text-xs ${m.penalty > 0 ? 'text-rose-400 font-bold' : 'text-slate-500'}">
          ${m.penalty > 0 ? '-' + Math.round(m.penalty) : '0'}
        </td>
        <td class="p-3 font-mono text-sm font-bold text-emerald-400">${isArchived ? '—' : m.live_score}</td>
        <td class="p-3 text-right space-x-1 whitespace-nowrap">${actionBtns}</td>
      </tr>
    `;
  }).join('');
}

function renderProviders() {
  const container = document.getElementById('providers-list');
  if (!container) return;
  if (!state.providers.length) {
    container.innerHTML = `<div class="card p-6 text-slate-500 text-sm">Провайдеры ещё не добавлены.</div>`;
    return;
  }

  const now = Date.now() / 1000;

  container.innerHTML = state.providers.map(p => {
    const cooldownLeft = p.cooldown_until && p.cooldown_until > now
      ? Math.round(p.cooldown_until - now)
      : 0;
    const cooldownBadge = cooldownLeft > 0
      ? `<span class="text-xs px-2 py-0.5 rounded bg-rose-900/50 text-rose-300">429: ждать ${cooldownLeft}с</span>`
      : '';

    return `
    <div class="card p-4 space-y-3">
      <div class="flex justify-between items-start">
        <div>
          <div class="flex items-center gap-2">
            <h3 class="font-bold text-white">${p.name}</h3>
            <span class="text-xs px-2 py-0.5 rounded bg-slate-800 text-slate-300">Ключей: ${p.keys_count}</span>
            ${p.proxy_url ? `<span class="text-xs px-2 py-0.5 rounded bg-amber-900/50 text-amber-300">Proxy</span>` : ''}
            ${p.only_free ? `<span class="text-xs px-2 py-0.5 rounded bg-emerald-900/50 text-emerald-300">:free only</span>` : ''}
            ${cooldownBadge}
          </div>
          <div class="text-xs text-slate-400 font-mono mt-1">${p.base_url}</div>
        </div>
        <label class="flex items-center gap-1.5 text-xs text-slate-300 cursor-pointer">
          <input type="checkbox" ${p.enabled ? 'checked' : ''} onchange="toggleProvider(${p.id}, this.checked)" />
          Активен
        </label>
      </div>

      <div class="flex flex-wrap gap-2 pt-2 border-t border-slate-800">
        <button onclick="syncProvider(${p.id}, this)"
          class="px-2.5 py-1.5 text-xs rounded bg-indigo-600 hover:bg-indigo-500 text-white">
          Стянуть модели с API
        </button>
        <button onclick="promptManualModel(${p.id})"
          class="px-2.5 py-1.5 text-xs rounded bg-slate-800 hover:bg-slate-700 text-slate-200">
          + Модель вручную
        </button>
        <button onclick="editProvider(${p.id})"
          class="px-2.5 py-1.5 text-xs rounded bg-slate-800 hover:bg-slate-700 text-slate-200">
          Изменить
        </button>
        <button onclick="deleteProvider(${p.id})"
          class="px-2.5 py-1.5 text-xs rounded bg-rose-900/50 hover:bg-rose-600 text-rose-200 ml-auto">
          Удалить
        </button>
      </div>
    </div>
  `}).join('');
}

function renderLogs() {
  const tbody = document.getElementById('logs-tbody');
  if (!tbody) return;
  if (!state.logs.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="p-6 text-center text-slate-500">Запросов пока не было.</td></tr>`;
    return;
  }

  tbody.innerHTML = state.logs.map(l => {
    const dt = new Date(l.timestamp * 1000).toLocaleTimeString();
    const ok = l.status.includes('OK');
    return `
      <tr>
        <td class="p-3 font-mono text-slate-400">${dt}</td>
        <td class="p-3"><span class="px-1.5 py-0.5 rounded bg-slate-800 text-sky-300 font-mono">${l.requested_tag}</span></td>
        <td class="p-3 font-mono text-white">${l.selected_provider} / ${l.selected_model}</td>
        <td class="p-3 font-mono text-slate-300">${l.ttft_ms} мс</td>
        <td class="p-3 font-bold ${ok ? 'text-emerald-400' : 'text-amber-400'}">${l.status}</td>
        <td class="p-3 text-slate-400 truncate max-w-xs">${l.details || '—'}</td>
      </tr>
    `;
  }).join('');
}

function renderPrompts() {
  const container = document.getElementById('prompts-list');
  if (!container) return;
  if (!state.prompts || !state.prompts.length) {
    container.innerHTML = `<div class="card p-6 text-slate-500 text-sm col-span-full">Промпты ещё не добавлены.</div>`;
    return;
  }

  container.innerHTML = state.prompts.map(p => {
    const boundModels = (state.models || []).filter(m => m.prompt_id === p.id);
    const roleClass = p.role_tag === 'orchestrator' ? 'bg-purple-900/40 text-purple-300 border-purple-500/60' : 'bg-sky-900/40 text-sky-300 border-sky-500/60';

    return `
      <div class="card p-4 space-y-3 flex flex-col justify-between">
        <div class="space-y-2">
          <div class="flex items-start justify-between gap-2">
            <div>
              <h3 onclick="openPromptModal(${p.id})" class="font-bold text-white hover:text-indigo-400 cursor-pointer transition text-base">${p.name}</h3>
              <div class="flex items-center gap-2 mt-1 flex-wrap">
                <span class="text-[10px] px-2 py-0.5 rounded border ${roleClass}">${p.role_tag}</span>
                <span class="text-xs font-mono text-slate-400">v${p.version}</span>
                <span class="text-xs text-slate-400">Успехов: ${p.success_count} | Ошибок: ${p.fail_count}</span>
              </div>
            </div>
            <label class="flex items-center gap-1.5 text-xs text-slate-300 cursor-pointer shrink-0">
              <input type="checkbox" ${p.is_active ? 'checked' : ''} onchange="togglePromptActive(${p.id}, this.checked)" />
              Активен
            </label>
          </div>

          <div class="text-xs text-slate-300 font-mono bg-slate-900/80 p-2 rounded border border-slate-800 line-clamp-2">
            ${p.prompt_text}
          </div>

          ${boundModels.length > 0 ? `
            <div class="text-xs text-slate-400">
              <span class="text-slate-500">Привязанные модели:</span>
              <div class="flex flex-wrap gap-1 mt-1">
                ${boundModels.map(m => `<span class="px-1.5 py-0.5 rounded bg-slate-800 text-slate-200 text-[10px] font-mono">${m.model_id}</span>`).join('')}
              </div>
            </div>
          ` : '<div class="text-xs text-slate-500">Нет привязанных моделей</div>'}
        </div>

        <div class="flex items-center gap-2 pt-2 border-t border-slate-800">
          <button onclick="openPromptModal(${p.id})" class="px-2.5 py-1.5 text-xs rounded bg-slate-800 hover:bg-slate-700 text-slate-200 transition">
            Открыть / Изменить
          </button>
          <button onclick="deletePrompt(${p.id})" class="px-2.5 py-1.5 text-xs rounded bg-rose-900/50 hover:bg-rose-600 text-rose-200 transition ml-auto">
            Удалить
          </button>
        </div>
      </div>
    `;
  }).join('');
}

function openProviderModal() {
  document.getElementById('modal-title').innerText = 'Добавить провайдера';
  document.getElementById('prov-id').value = '';
  document.getElementById('prov-name').value = '';
  document.getElementById('prov-url').value = '';
  document.getElementById('prov-keys').value = '';
  document.getElementById('prov-proxy').value = '';
  document.getElementById('prov-only-free').checked = true;
  document.getElementById('provider-modal').classList.remove('hidden');
  document.getElementById('provider-modal').classList.add('flex');
}

function editProvider(id) {
  const p = state.providers.find(x => x.id === id);
  if (!p) return;
  document.getElementById('modal-title').innerText = 'Редактировать провайдера';
  document.getElementById('prov-id').value = p.id;
  document.getElementById('prov-name').value = p.name;
  document.getElementById('prov-url').value = p.base_url;
  document.getElementById('prov-keys').value = p.api_keys_text;
  document.getElementById('prov-proxy').value = p.proxy_url || '';
  document.getElementById('prov-only-free').checked = !!p.only_free;
  document.getElementById('provider-modal').classList.remove('hidden');
  document.getElementById('provider-modal').classList.add('flex');
}

function closeProviderModal() {
  document.getElementById('provider-modal').classList.add('hidden');
  document.getElementById('provider-modal').classList.remove('flex');
}

function openPromptModal(id = null) {
  const modal = document.getElementById('prompt-modal');
  if (!modal) return;
  
  const idEl = document.getElementById('prompt-edit-id');
  const nameEl = document.getElementById('prompt-edit-name');
  const roleEl = document.getElementById('prompt-edit-role');
  const textEl = document.getElementById('prompt-edit-text');
  const evolveInputEl = document.getElementById('prompt-edit-evolve');
  const boundModelsEl = document.getElementById('prompt-bound-models');
  const evolveReasonEl = document.getElementById('prompt-evolve-reason');
  const evolveBtn = document.getElementById('btn-evolve-prompt');
  const rollbackBtn = document.getElementById('btn-rollback-prompt');
  const modalTitle = document.getElementById('prompt-modal-title');

  if (id) {
    const p = (state.prompts || []).find(x => x.id === id);
    if (!p) return;
    if (modalTitle) modalTitle.innerText = `Редактировать промпт #${p.id} (v${p.version})`;
    if (idEl) idEl.value = p.id;
    if (nameEl) nameEl.value = p.name || '';
    if (roleEl) roleEl.value = p.role_tag || 'chat';
    if (textEl) textEl.value = p.prompt_text || '';
    if (evolveInputEl) evolveInputEl.value = '';

    const boundModels = (state.models || []).filter(m => m.prompt_id === p.id);
    if (boundModelsEl) {
      boundModelsEl.innerHTML = boundModels.length
        ? boundModels.map(m => `<span class="px-1.5 py-0.5 rounded bg-slate-800 text-slate-200 text-xs font-mono">${m.model_id}</span>`).join('')
        : '<span class="text-slate-500 text-xs">Нет привязанных моделей</span>';
    }

    if (evolveReasonEl) {
      evolveReasonEl.innerText = p.last_evolved_reason ? `Причина последней эволюции: ${p.last_evolved_reason}` : '';
      evolveReasonEl.classList.toggle('hidden', !p.last_evolved_reason);
    }

    if (evolveBtn) evolveBtn.classList.remove('hidden');
    if (rollbackBtn) {
      if (p.prev_prompt) {
        rollbackBtn.classList.remove('hidden');
      } else {
        rollbackBtn.classList.add('hidden');
      }
    }
  } else {
    if (modalTitle) modalTitle.innerText = 'Создать новый промпт';
    if (idEl) idEl.value = '';
    if (nameEl) nameEl.value = '';
    if (roleEl) roleEl.value = 'chat';
    if (textEl) textEl.value = '';
    if (evolveInputEl) evolveInputEl.value = '';
    if (boundModelsEl) boundModelsEl.innerHTML = '<span class="text-slate-500 text-xs">Новый промпт еще не создан</span>';
    if (evolveReasonEl) {
      evolveReasonEl.innerText = '';
      evolveReasonEl.classList.add('hidden');
    }
    if (evolveBtn) evolveBtn.classList.add('hidden');
    if (rollbackBtn) rollbackBtn.classList.add('hidden');
  }

  modal.classList.remove('hidden');
  modal.classList.add('flex');
}

function closePromptModal() {
  const modal = document.getElementById('prompt-modal');
  if (!modal) return;
  modal.classList.add('hidden');
  modal.classList.remove('flex');
}

async function savePrompt() {
  const idEl = document.getElementById('prompt-edit-id');
  const id = idEl ? idEl.value : '';
  const payload = {
    name: document.getElementById('prompt-edit-name').value.trim(),
    role_tag: document.getElementById('prompt-edit-role').value,
    prompt_text: document.getElementById('prompt-edit-text').value,
  };

  if (!payload.name || !payload.prompt_text) {
    alert('Название и текст промпта обязательны');
    return;
  }

  try {
    const url = id ? `/api/prompts/${id}` : '/api/prompts';
    const method = id ? 'PATCH' : 'POST';
    const res = await fetch(url, {
      method,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) {
      alert(data.detail || 'Ошибка сохранения промпта');
    } else {
      closePromptModal();
      await fetchState();
    }
  } catch (e) {
    alert('Сетевая ошибка при сохранении промпта: ' + e.message);
  }
}

async function evolvePromptUI() {
  const idEl = document.getElementById('prompt-edit-id');
  const id = idEl ? idEl.value : '';
  if (!id) return;
  const evolveInputEl = document.getElementById('prompt-edit-evolve');
  const reason = evolveInputEl ? evolveInputEl.value.trim() : '';

  try {
    const res = await fetch(`/api/prompts/${id}/evolve`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ reason }),
    });
    const data = await res.json();
    if (!res.ok) {
      alert('Ошибка эволюции: ' + (data.detail || res.status));
    } else {
      alert(`Успешно! Новая версия v${data.version || ''}`);
      await fetchState();
      openPromptModal(parseInt(id));
    }
  } catch (e) {
    alert('Сетевая ошибка при эволюции: ' + e.message);
  }
}

async function rollbackPromptUI() {
  const idEl = document.getElementById('prompt-edit-id');
  const id = idEl ? idEl.value : '';
  if (!id) return;
  if (!confirm('Откатить промпт к предыдущей версии?')) return;

  try {
    const res = await fetch(`/api/prompts/${id}/rollback`, {
      method: 'POST',
    });
    const data = await res.json();
    if (!res.ok) {
      alert('Ошибка отката: ' + (data.detail || res.status));
    } else {
      alert('Промпт откачен!');
      await fetchState();
      openPromptModal(parseInt(id));
    }
  } catch (e) {
    alert('Сетевая ошибка при откате: ' + e.message);
  }
}

async function deletePrompt(id) {
  if (!confirm('Удалить этот промпт?')) return;
  try {
    const res = await fetch(`/api/prompts/${id}`, { method: 'DELETE' });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      alert('Ошибка удаления: ' + (data.detail || res.status));
    }
    await fetchState();
  } catch (e) {
    alert('Сетевая ошибка при удалении: ' + e.message);
  }
}

async function togglePromptActive(id, isActive) {
  try {
    await fetch(`/api/prompts/${id}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ is_active: isActive ? 1 : 0 }),
    });
  } finally {
    await fetchState();
  }
}

function applyPreset(name, url, onlyFree) {
  const keysEl = document.getElementById('prov-keys');
  if (keysEl.value.trim() && !confirm('Поле API-ключей не пустое. Очистить его при смене шаблона?')) {
    // ничего не очищаем
  } else {
    keysEl.value = '';
  }
  document.getElementById('prov-name').value = name;
  document.getElementById('prov-url').value = url;
  document.getElementById('prov-only-free').checked = onlyFree;
}

async function saveProvider() {
  const id = document.getElementById('prov-id').value;
  const existing = id ? state.providers.find(p => p.id === parseInt(id)) : null;
  const enabled = existing ? !!existing.enabled : true;

  const payload = {
    name: document.getElementById('prov-name').value.trim(),
    base_url: document.getElementById('prov-url').value.trim(),
    api_keys_text: document.getElementById('prov-keys').value,
    proxy_url: document.getElementById('prov-proxy').value.trim(),
    only_free: document.getElementById('prov-only-free').checked,
    enabled: enabled,
  };

  if (!payload.name || !payload.base_url) {
    alert('Название и Base URL обязательны');
    return;
  }

  const btn = document.getElementById('btn-save-prov');
  btn.disabled = true;
  btn.innerText = 'Сохранение...';

  try {
    const url = id ? `/api/providers/${id}` : '/api/providers';
    const method = id ? 'PUT' : 'POST';
    const res = await fetch(url, {
      method,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) {
      alert(data.detail || 'Ошибка сохранения');
    } else {
      closeProviderModal();
      await fetchState();
      if (data.sync && !data.sync.ok) {
        alert('Провайдер сохранён, но авто-загрузка моделей вернула ошибку: ' + data.sync.error);
      }
    }
  } catch (e) {
    alert('Сетевая ошибка при сохранении: ' + e.message);
  } finally {
    btn.disabled = false;
    btn.innerText = 'Сохранить и загрузить модели';
  }
}

async function toggleProvider(id, enabled) {
  const p = state.providers.find(x => x.id === id);
  if (!p) return;
  try {
    await fetch(`/api/providers/${id}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        name: p.name,
        base_url: p.base_url,
        api_keys_text: p.api_keys_text,
        proxy_url: p.proxy_url || '',
        only_free: !!p.only_free,
        enabled: enabled,
      }),
    });
  } finally {
    await fetchState();
  }
}

async function deleteProvider(id) {
  if (!confirm('Удалить провайдера и все его модели?')) return;
  try {
    await fetch(`/api/providers/${id}`, { method: 'DELETE' });
  } finally {
    await fetchState();
  }
}

async function syncProvider(id, btn) {
  btn.disabled = true;
  btn.innerText = 'Загрузка...';
  try {
    const res = await fetch(`/api/providers/${id}/sync`, { method: 'POST' });
    const data = await res.json();
    if (!data.ok) {
      alert('Ошибка синхронизации: ' + data.error);
    } else {
      alert(`Готово! Добавлено новых моделей: ${data.added}, уже было: ${data.existing}`);
    }
    await fetchState();
  } catch (e) {
    alert('Сетевая ошибка: ' + e.message);
  } finally {
    btn.disabled = false;
    btn.innerText = 'Стянуть модели с API';
  }
}

async function promptManualModel(providerId) {
  const modelId = prompt('Введите точное имя модели (например: glm-4.6v-flash):');
  if (!modelId || !modelId.trim()) return;
  try {
    await fetch('/api/models/manual', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ provider_id: providerId, model_id: modelId.trim() }),
    });
  } finally {
    await fetchState();
  }
}

async function toggleTag(id, field, val) {
  await patchModel(id, { [field]: val });
}

async function patchModel(id, patch) {
  try {
    await fetch(`/api/models/${id}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    });
  } finally {
    await fetchState();
  }
}

async function unarchiveModel(id) {
  await patchModel(id, {
    archived: 0,
    archive_reason: '',
    enabled: 1,
    penalty: 0,
  });
}

async function clearArchived() {
  if (!confirm('Удалить все архивные модели? Это действие необратимо.')) return;
  try {
    const res = await fetch('/api/models/archived', { method: 'DELETE' });
    const data = await res.json();
    if (data.ok) {
      alert(`Удалено моделей: ${data.deleted}`);
    }
  } finally {
    await fetchState();
  }
}

async function deleteModel(id) {
  if (!confirm('Удалить модель из базы роутера?')) return;
  try {
    await fetch(`/api/models/${id}`, { method: 'DELETE' });
  } finally {
    await fetchState();
  }
}

async function probeModel(id, btn) {
  btn.disabled = true;
  btn.innerText = '...';
  try {
    const res = await fetch(`/api/models/${id}/probe`, { method: 'POST' });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      alert('Ошибка теста: ' + (data.detail || res.status));
    }
  } catch (e) {
    alert('Сетевая ошибка при тесте: ' + e.message);
  } finally {
    btn.disabled = false;
    btn.innerText = 'Тест';
    await fetchState();
  }
}

async function probeAllModels() {
  const activeCount = state.models.filter(m => !m.archived && m.enabled && m.provider_enabled).length;
  if (!activeCount) {
    alert('Нет активных моделей для теста.');
    return;
  }
  if (!confirm(`Будет протестировано ${activeCount} моделей последовательно. Это может занять несколько минут. Продолжить?`)) {
    return;
  }
  const btn = document.getElementById('btn-probe-all');
  btn.disabled = true;
  btn.innerText = 'Тестируем все модели...';
  try {
    const res = await fetch('/api/probe-all', { method: 'POST' });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      alert('Ошибка: ' + (data.detail || res.status));
    }
  } catch (e) {
    alert('Сетевая ошибка: ' + e.message);
  } finally {
    btn.disabled = false;
    btn.innerText = 'Протестировать все модели';
    await fetchState();
  }
}

async function loadMemoryGraph() {
  const container = document.getElementById('memory-graph-list');
  if (!container) return;
  try {
    const res = await fetch('/api/memory/graph');
    if (!res.ok) {
      container.innerHTML = `<div class="text-xs text-slate-500 p-3">Не удалось загрузить граф памяти.</div>`;
      return;
    }
    const data = await res.json();
    const nodes = data.nodes || data;
    if (!nodes || !nodes.length) {
      container.innerHTML = `<div class="text-xs text-slate-500 p-3 col-span-full">Граф памяти пуст.</div>`;
      return;
    }
    container.innerHTML = nodes.map(n => {
      const id = n.id !== undefined ? n.id : (n.key || n.name);
      const nodeType = n.node_type || n.type || 'node';
      const status = n.status || 'active';
      const title = n.title || n.name || 'Без названия';
      const content = n.content || n.description || '';
      const edges = n.edges || n.links || n.related || [];
      const edgesStr = Array.isArray(edges) && edges.length ? `<div class="text-[10px] text-slate-400 mt-1">Связи: ${edges.join(', ')}</div>` : '';

      return `
        <div class="card p-3 relative space-y-1.5 text-xs bg-slate-900/60 border border-slate-800 rounded-lg">
          <div class="flex items-center justify-between gap-2">
            <span class="px-1.5 py-0.5 rounded bg-purple-900/40 text-purple-300 text-[10px] font-mono">${nodeType}</span>
            <div class="flex items-center gap-2">
              <span class="px-1.5 py-0.5 rounded ${status === 'completed' ? 'bg-emerald-900/40 text-emerald-300' : 'bg-amber-900/40 text-amber-300'} text-[10px]">${status}</span>
              <button onclick="deleteMemoryNode('${id}')" class="text-slate-500 hover:text-rose-400 text-sm font-bold px-1">&times;</button>
            </div>
          </div>
          <div class="font-bold text-white">${title}</div>
          ${content ? `<div class="text-slate-300 text-[11px] line-clamp-3">${content}</div>` : ''}
          ${edgesStr}
        </div>
      `;
    }).join('');
  } catch (e) {
    console.error('Ошибка загрузки графа памяти:', e);
    container.innerHTML = `<div class="text-xs text-rose-400 p-3">Ошибка загрузки графа памяти.</div>`;
  }
}

async function completeActiveTask() {
  try {
    const res = await fetch('/api/memory/complete', { method: 'POST' });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      alert('Ошибка завершения задачи: ' + (data.detail || res.status));
    }
    await loadMemoryGraph();
  } catch (e) {
    alert('Сетевая ошибка: ' + e.message);
  }
}

async function deleteMemoryNode(id) {
  if (!confirm('Удалить этот узел памяти?')) return;
  try {
    const res = await fetch(`/api/memory/node/${id}`, { method: 'DELETE' });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      alert('Ошибка удаления узла: ' + (data.detail || res.status));
    }
    await loadMemoryGraph();
  } catch (e) {
    alert('Сетевая ошибка: ' + e.message);
  }
}

async function clearLogs() {
  await fetch('/api/logs', { method: 'DELETE' });
  await fetchState();
}

fetchState();
loadMemoryGraph();
renderPrompts();
setInterval(fetchState, 4000);
