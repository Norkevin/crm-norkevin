(() => {
  const localState = {
    get(key) { try { return sessionStorage.getItem(key); } catch (_) { return null; } },
    set(key, value) { try { sessionStorage.setItem(key, value); } catch (_) { /* Browser storage is optional. */ } },
    remove(key) { try { sessionStorage.removeItem(key); } catch (_) { /* Browser storage is optional. */ } }
  };
  if (document.querySelector('[data-teams-owner]')) {
    const back = document.querySelector('[data-teams-back]');
    const current = location.pathname + location.search;
    const scroller = () => {
      const main = document.querySelector('main');
      return main && main.scrollHeight > main.clientHeight ? main : document.scrollingElement;
    };
    let previousIsTeams = false;
    try {
      const previous = new URL(document.referrer);
      if (previous.origin === location.origin && /^\/teams(?:\/|$)/.test(previous.pathname)
          && previous.pathname + previous.search !== location.pathname + location.search) {
        back.href = previous.pathname + previous.search + previous.hash;
        back.textContent = '← Volver a la vista anterior';
        previousIsTeams = true;
      }
    } catch (_) { /* Direct visits keep a useful, local destination. */ }
    window.addEventListener('pagehide', () => localState.set(`flow-teams-scroll:${current}`, String(scroller().scrollTop)));
    back?.addEventListener('click', event => {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      const target = new URL(back.href, location.origin);
      localState.set('flow-teams-restore-scroll', target.pathname + target.search);
      if (previousIsTeams && window.history.length > 1) {
        event.preventDefault();
        window.history.back();
      }
    });
    if (localState.get('flow-teams-restore-scroll') === current) {
      localState.remove('flow-teams-restore-scroll');
      requestAnimationFrame(() => { scroller().scrollTop = Number(localState.get(`flow-teams-scroll:${current}`)) || 0; });
    }
  }
  document.querySelectorAll('.ft-list-filter select').forEach(select => {
    select.addEventListener('change', () => select.form.requestSubmit());
  });
  const feedback = document.querySelector('#ft-feedback');
  const showError = (message, source) => {
    const inline = source?.querySelector('[data-calendar-error]');
    if (inline) { inline.textContent = message; inline.hidden = false; return; }
    feedback.textContent = message;
    feedback.hidden = false;
    feedback.scrollIntoView({block: 'center', behavior: 'smooth'});
  };
  async function send(data, button, source) {
    if (button.disabled) return;
    const file = source.elements?.file?.files[0];
    const fileLimit = 10;
    if (file && file.size > fileLimit * 1024 * 1024) { showError(`El archivo supera ${fileLimit} MB.`); return; }
    const key = source.dataset.commandKey || crypto.randomUUID?.() ||
      Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
    const body = JSON.stringify({...data, key});
    // Retrying an uncertain result keeps the same key and exact content.
    if (source.dataset.commandBody && source.dataset.commandBody !== body) {
      showError('Hay un registro pendiente de comprobar. Recarga para revisar el historial antes de cambiarlo.');
      return;
    }
    source.dataset.commandKey = key;
    source.dataset.commandBody = body;
    const originalLabel = button.textContent;
    if (data.action === 'calendar_sync') {
      const inline = source.querySelector('[data-calendar-error]');
      if (inline) inline.hidden = true;
      button.textContent = data.scope === 'pending_invitations' ? 'Preparando invitaciones…' : data.send_at ? 'Guardando programación…' : 'Preparando invitación…';
    } else button.textContent = data.action === 'logout' ? 'Cerrando sesión…' : 'Guardando…';
    button.disabled = true;
    try {
      let endpoint = source.dataset.endpoint || window.flowTeamsEndpoint || '/api/teams/command';
      let headers = {'Content-Type': 'application/json', 'X-Teams-CSRF': window.flowTeamsCSRF};
      let payload = body;
      if (source.dataset.upload) {
        endpoint = source.dataset.endpoint || '/api/teams/documents/upload';
        payload = new FormData(source);
        payload.set('key', key);
        if (data.action === 'payment') payload.set('allocations', JSON.stringify(data.allocations));
        delete headers['Content-Type'];
      }
      const response = await fetch(endpoint, {method: 'POST', headers, body: payload});
      const result = await response.json();
      if (!response.ok) {
        if (response.status < 500) {
          delete source.dataset.commandKey;
          delete source.dataset.commandBody;
        }
        throw new Error(result.error || 'No se pudo guardar. Recarga y comprueba tu sesión.');
      }
      if (result.warnings?.length) localState.set('flow-teams-message', result.warnings.join(' '));
      if (data.action === 'job_classification') {
        const messages = {archived:'Boda archivada en Teams.', not_applicable:'Boda marcada como no aplica.', included:'Boda incluida en Teams.'};
        localState.set('flow-teams-classification', JSON.stringify({message:messages[data.state],
          job_id:data.job_id, state:source.dataset.before || 'included', version:result.record.version,
          undo:data.state !== 'included' && source.dataset.isUndo !== 'true'}));
      }
      if (data.action === 'logout') { location.href = '/teams-portal/login'; return; }
      location.reload();
    } catch (error) {
      showError(source.dataset.commandKey ? 'No se confirmó el resultado. Reintenta el mismo formulario o recarga para revisar el historial.' : error.message, source);
      button.disabled = false;
      button.textContent = originalLabel;
    }
  }
  // Native pickers keep ISO values; the visible caption uses the stored day only.
  const formatDate = value => {
    if (!value) return 'Selecciona una fecha';
    const [year, month, day] = value.slice(0, 10).split('-').map(Number);
    const date = new Intl.DateTimeFormat('es-GT', {weekday:'long',day:'numeric', month:'long', year:'numeric', timeZone:'UTC'})
      .format(new Date(Date.UTC(year, month - 1, day)));
    return date + (value.length > 10 ? ' · ' + value.slice(11, 16) : '');
  };
  const dateControls = scope => scope.querySelectorAll('input[type="date"],input[type="datetime-local"]').forEach(input => {
    const existing = input.closest('.ft-date-control');
    const control = existing || document.createElement('span');
    control.className = 'ft-date-control';
    const caption = existing?.querySelector('.ft-date-caption') || document.createElement('span');
    caption.className = 'ft-date-caption';
    caption.setAttribute('aria-hidden', 'true');
    if (!existing) { input.before(control); control.append(caption, input); }
    const update = () => { caption.textContent = formatDate(input.value); };
    input.addEventListener('input', update); input.addEventListener('change', update);
    input.addEventListener('click', () => { try { input.showPicker?.(); } catch (_) { /* Native keyboard fallback. */ } });
    update();
  });
  dateControls(document);
  document.querySelectorAll('[data-schedule-toggle]').forEach(select => {
    const fields = select.form.querySelector('[data-schedule-fields]');
    const source = select.form.querySelector('[data-schedule-source]');
    const personal = select.form.querySelector('[data-personal-schedule]');
    const general = select.form.querySelector('[data-general-schedule]');
    const update = () => {
      const inherited = source?.value === 'general';
      if (personal) { personal.hidden = inherited; general.hidden = !inherited; select.disabled = inherited; }
      fields.hidden = inherited || select.value === 'true';
      fields.querySelectorAll('input').forEach(input => { input.disabled = fields.hidden; input.required = !fields.hidden; });
    };
    source?.addEventListener('change', update);
    select.addEventListener('change', update); update();
  });
  document.querySelectorAll('[data-travel-toggle]').forEach(select => {
    const fields = select.form.querySelector('[data-travel-fields]');
    const update = () => {
      fields.hidden = select.value !== 'true';
      fields.querySelectorAll('input[type="date"]').forEach(input => { input.required = !fields.hidden; });
    };
    select.addEventListener('change', update); update();
  });
  document.querySelectorAll('form[data-command="calendar_sync"] input[name="send_at"]').forEach(input => {
    const button = input.form.querySelector('[data-calendar-submit]');
    const update = () => { button.textContent = input.value
      ? (button.dataset.team ? 'Programar para el equipo' : 'Programar invitación por correo')
      : (button.dataset.team ? 'Enviar invitaciones al equipo' : button.dataset.sendLabel || 'Enviar invitación por correo'); };
    input.addEventListener('input', update); input.addEventListener('change', update); update();
  });
  document.querySelectorAll('form[data-command="schedule"]').forEach(form => {
    const rows = form.querySelector('[data-schedule-rows]');
    const prototype = rows.firstElementChild.cloneNode(true);
    form.querySelector('[data-add-quota]').addEventListener('click', () => {
      const row = prototype.cloneNode(true);
      row.querySelectorAll('input').forEach(input => { input.value = ''; });
      rows.append(row); dateControls(row); row.querySelector('input').focus();
    });
    rows.addEventListener('click', event => {
      if (event.target.closest('[data-remove-quota]') && rows.children.length > 1)
        event.target.closest('.ft-schedule-row').remove();
    });
  });
  document.querySelectorAll('form[data-command]').forEach(form => {
    form.addEventListener('submit', event => {
      event.preventDefault();
      const data = Object.fromEntries(new FormData(form));
      data.action = form.dataset.command;
      if (data.action === 'schedule') data.plan = [...form.querySelectorAll('.ft-schedule-row')]
        .map(row => `${row.querySelector('[data-quota-date]').value} ${row.querySelector('[data-quota-amount]').value}`).join('\n');
      if ('version' in data) data.version = Number(data.version);
      if ('terms_version' in data) data.terms_version = Number(data.terms_version);
      if ('schedule_pending' in data) data.schedule_pending = data.schedule_pending === 'true';
      if (data.action === 'travel') data.enabled = data.enabled === 'true';
      if (data.action === 'assignment_travel') data.personal = data.personal === 'true';
      if ('active' in data) data.active = data.active === 'true';
      if (data.action === 'operation') data.reviewed = form.elements.reviewed.checked;
      if (data.action === 'payment') {
        data.allocations = data.cost_id ? [{cost_id: data.cost_id, amount: data.amount}] : [...form.querySelectorAll('[data-cost-id]')]
          .filter(input => !input.closest('[data-beneficiary]').hidden && Number(input.value) > 0)
          .map(input => ({cost_id: input.dataset.costId, amount: input.value}));
      }
      if (data.action === 'settlement') data.allocations = [...form.querySelectorAll('[data-cost-id]')]
        .filter(input => Number(input.value) > 0).map(input => ({cost_id: input.dataset.costId, amount: input.value}));
      if (data.action === 'cost_shared') data.distribution = [...form.querySelectorAll('[data-job-id]')]
        .filter(input => Number(input.value) > 0).map(input => ({job_id: input.dataset.jobId, amount: input.value}));
      if (form.dataset.upload) {
        data.audience_ids = new FormData(form).getAll('audience_ids');
        const file = form.elements.file?.files[0];
        data.file = file ? {name: file.name, size: file.size, modified: file.lastModified} : null;
      }
      send(data, event.submitter || form.querySelector('button'), form);
    });
  });
  document.querySelectorAll('[data-action]').forEach(button => button.addEventListener('click', () => {
    if (button.dataset.confirm && !window.confirm(button.dataset.confirm)) return;
    const data = {action: button.dataset.action, id: button.dataset.id, version: Number(button.dataset.version)};
    if (button.dataset.status) data.status = button.dataset.status;
    send(data, button, button);
  }));
  document.querySelectorAll('[data-classify]').forEach(button => button.addEventListener('click', () => {
    const needsConfirmation = button.dataset.classify === 'not_applicable' && button.dataset.commitments === 'true';
    const commit = (trigger = button) => send({action:'job_classification', job_id:button.dataset.jobId, version:Number(button.dataset.version),
      state:button.dataset.classify, confirmed:needsConfirmation}, trigger, button);
    if (!needsConfirmation) { commit(); return; }
    const menu = button.closest('.ft-job-menu');
    if (menu.querySelector('[data-classification-confirm]')) return;
    const notice = document.createElement('section'); notice.dataset.classificationConfirm = '';
    notice.className = 'ft-classification-confirm'; notice.setAttribute('role','group');
    const text = document.createElement('p');
    text.textContent = 'Esta boda tiene asignaciones o movimientos. Se conservarán las coberturas, invitaciones y pagos pendientes.';
    const confirmButton = document.createElement('button'); confirmButton.type = 'button';
    confirmButton.className = 'sn-btn sn-btn-primary'; confirmButton.textContent = 'Confirmar no aplica';
    const cancel = document.createElement('button'); cancel.type = 'button'; cancel.className = 'sn-btn'; cancel.textContent = 'Cancelar';
    confirmButton.addEventListener('click', () => commit(confirmButton));
    cancel.addEventListener('click', () => { notice.remove(); button.focus(); });
    notice.append(text,confirmButton,cancel); button.after(notice); confirmButton.focus();
  }));
  document.querySelectorAll('select[name="member_id"]').forEach(select => select.addEventListener('change', () => {
    const form = select.form;
    if (form.dataset.command !== 'assignment') return;
    const option = select.selectedOptions[0];
    form.elements.amount.value = option.dataset.rate || '';
  }));
  const beneficiary = document.querySelector('#ft-beneficiary');
  if (beneficiary) beneficiary.addEventListener('change', () => {
    document.querySelectorAll('[data-beneficiary]').forEach(row => {
      row.hidden = row.dataset.beneficiary !== beneficiary.value;
      row.querySelector('input').value = '0';
    });
    beneficiary.form.elements.amount.value = '0.00';
  });
  let paymentTrigger;
  document.querySelectorAll('[data-pay-beneficiary]').forEach(button => button.addEventListener('click', () => {
    if (beneficiary.form.dataset.commandKey) {
      showError('Hay un abono pendiente de confirmar. Recarga y revisa el historial antes de registrar otro.'); return;
    }
    beneficiary.form.reset();
    beneficiary.form.querySelectorAll('input[type="date"]').forEach(input => input.dispatchEvent(new Event('input')));
    beneficiary.value = button.dataset.payBeneficiary;
    beneficiary.dispatchEvent(new Event('change'));
    const editor = document.querySelector('#ft-payment-editor');
    paymentTrigger = button;
    button.closest('[role="tabpanel"]').append(editor);
    editor.hidden = false;
    const full = button.hasAttribute('data-pay-full');
    editor.querySelector('[data-payment-title]').textContent = `${full ? 'Pago completo' : 'Abono'} a ${button.dataset.payName}`;
    editor.querySelector('[data-payment-help]').textContent = button.dataset.payCost
      ? 'Este registro corresponde al vencimiento seleccionado. Ajusta el importe si hiciste un abono parcial.'
      : 'Revisa cuánto pagaste a cada concepto. Puedes ajustar los importes antes de guardar.';
    if (full) {
      editor.querySelectorAll('[data-beneficiary]:not([hidden]) input').forEach(input => { input.value = input.max; });
      beneficiary.form.dispatchEvent(new Event('input'));
    }
    if (button.dataset.payCost) {
      editor.querySelector('[data-payment-title]').textContent = `Registrar pago a ${button.dataset.payName}`;
      editor.querySelectorAll('[data-beneficiary]').forEach(row => {
        const input = row.querySelector('input');
        row.hidden = input.dataset.costId !== button.dataset.payCost;
        input.value = row.hidden ? '0' : button.dataset.payAmount;
      });
      beneficiary.form.dispatchEvent(new Event('input'));
    }
    editor.scrollIntoView({block:'start', behavior:'smooth'});
    editor.querySelector('[data-beneficiary]:not([hidden]) input').focus({preventScroll:true});
  }));
  document.querySelector('[data-payment-cancel]')?.addEventListener('click', () => {
    document.querySelector('#ft-payment-editor').hidden = true;
    paymentTrigger?.focus();
  });
  if (beneficiary) beneficiary.form.addEventListener('input', () => {
    const total = [...beneficiary.form.querySelectorAll('[data-cost-id]')]
      .filter(input => !input.closest('[data-beneficiary]').hidden)
      .reduce((sum, input) => sum + Math.round(Number(input.value || 0) * 100), 0);
    beneficiary.form.elements.amount.value = (total / 100).toFixed(2);
  });
  document.querySelectorAll('[data-job-tab]').forEach(button => {
    const activate = () => {
      for (const link of document.querySelectorAll('.ft-portal .ft-brand-tabs a')) {
        const url = new URL(link.href);
        url.searchParams.set('tab', button.dataset.jobTab);
        link.href = url.href;
      }
      localState.set(`flow-teams-tab:${location.pathname}`, button.dataset.jobTab);
      document.querySelectorAll('[data-job-tab]').forEach(tab => {
        const selected = tab === button;
        tab.setAttribute('aria-selected', String(selected));
        tab.tabIndex = selected ? 0 : -1;
        document.querySelector(`#ft-job-${tab.dataset.jobTab}`).hidden = !selected;
      });
    };
    button.addEventListener('click', activate);
    button.addEventListener('keydown', event => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      const tabs = [...document.querySelectorAll('[data-job-tab]')];
      let index = tabs.indexOf(button);
      index = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length-1 :
        (index + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length;
      tabs[index].click(); tabs[index].focus();
    });
  });
  document.querySelectorAll('[data-open-job-tab]').forEach(button => button.addEventListener('click', () => {
    document.querySelector(`[data-job-tab="${button.dataset.openJobTab}"]`)?.click();
    document.querySelector(`[data-job-tab="${button.dataset.openJobTab}"]`)?.focus();
  }));
  const rememberedTab = new URLSearchParams(location.search).get('tab') || localState.get(`flow-teams-tab:${location.pathname}`);
  const restoreTab = [...document.querySelectorAll('[data-job-tab]')]
    .find(button => button.dataset.jobTab === rememberedTab);
  if (restoreTab && (!window.flowTeamsPortalOverview || new URLSearchParams(location.search).has('tab'))) restoreTab.click();
  const copyText = async text => {
    try { await navigator.clipboard.writeText(text); }
    catch (_) { throw new Error('No se pudo copiar. Selecciona el enlace o mensaje y cópialo manualmente.'); }
  };
  document.querySelectorAll('[data-enrollment-link]').forEach(section => {
    const create = section.querySelector('[data-create-enrollment]');
    const renew = section.querySelector('[data-renew-enrollment]');
    const input = section.querySelector('[data-enrollment-url]');
    const load = async (replace = false) => {
      create.disabled = renew.disabled = true;
      try {
        const response = await fetch('/api/teams/enrollment-link', {method:'POST', headers:{
          'Content-Type':'application/json', 'X-Teams-CSRF':window.flowTeamsCSRF}, body:JSON.stringify({renew:replace})});
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || 'No se pudo crear el enlace de registro.');
        input.value = data.url;
        section.querySelector('[data-open-enrollment]').href = data.url;
        section.querySelector('[data-enrollment-result]').hidden = false;
        create.textContent = 'Ver enlace de registro';
      } catch (error) { showError(error.message); }
      finally { create.disabled = renew.disabled = false; }
    };
    create.addEventListener('click', () => load());
    renew.addEventListener('click', () => {
      if (confirm('El enlace anterior dejará de aceptar registros. Los miembros ya registrados se conservan. ¿Crear uno nuevo?')) load(true);
    });
    section.querySelector('[data-copy-enrollment]').addEventListener('click', async () => {
      try { await copyText(input.value); showError('Enlace de registro copiado. Listo para compartir.'); }
      catch (error) { showError(error.message); }
    });
  });
  document.querySelectorAll('[data-personal-access]').forEach(section => {
    const create = section.querySelector('[data-access]');
    const output = section.querySelector('[data-access-output]');
    let link = '';
    create.addEventListener('click', async () => {
      create.disabled = true;
      try {
        const response = await fetch('/api/teams/access', {method:'POST',headers:{'Content-Type':'application/json',
          'X-Teams-CSRF':window.flowTeamsCSRF}, body:JSON.stringify({member_id:create.dataset.access})});
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || 'No se pudo crear el enlace.');
        link = data.login_url;
        output.textContent = `${data.message}\n${link}`; output.hidden = false;
        section.querySelector('[data-copy-access]').disabled = false;
        section.querySelector('[data-share-access]').disabled = false;
        create.textContent = 'Crear otro enlace';
        section.querySelector('[data-share-text]').value = `Hola, ${section.dataset.memberName}. Te comparto tu acceso personal al equipo de ${section.dataset.brandName}: ${link}\n\nPodés volver a abrirlo desde tu teléfono o computadora para consultar tus coberturas y pagos. Es privado y no necesitás contraseña.`;
        section.querySelector('[data-share-message]').hidden = true;
      } catch (error) { showError(error.message); }
      finally { create.disabled = false; }
    });
    section.querySelector('[data-copy-access]').addEventListener('click', async () => {
      try { await copyText(link); showError('Enlace personal copiado.'); } catch (error) { showError(error.message); }
    });
    section.querySelector('[data-share-access]').addEventListener('click', () => {
      section.querySelector('[data-share-message]').hidden = false;
      section.querySelector('[data-share-text]').focus();
    });
    section.querySelector('[data-copy-message]').addEventListener('click', async () => {
      try { await copyText(section.querySelector('[data-share-text]').value); showError('Mensaje copiado. Listo para que lo revises y envíes.'); } catch (error) { showError(error.message); }
    });
  });
  document.querySelector('[data-open-payments]')?.addEventListener('click', () => {
    document.querySelector('[data-job-tab="expenses"]').click();
    document.querySelector('#ft-job-expenses').scrollIntoView({block:'start'});
  });
  if (new URLSearchParams(location.search).get('tab') === 'expenses')
    document.querySelector('[data-job-tab="expenses"]')?.click();
  const openLinkedEditor = () => {
    let id;
    try { id = decodeURIComponent(location.hash.slice(1)); } catch (_) { return; }
    const target = document.getElementById(id);
    if (!target?.closest('.ft')) return;
    const pane = target.closest('[role="tabpanel"]');
    if (pane) document.querySelector(`[data-job-tab][aria-controls="${pane.id}"]`)?.click();
    for (let parent = target; parent; parent = parent.parentElement)
      if (parent.tagName === 'DETAILS') parent.open = true;
    target.scrollIntoView({block:'start'});
  };
  window.addEventListener('hashchange', openLinkedEditor);
  if (location.hash) openLinkedEditor();
  document.querySelectorAll('[data-search]').forEach(input => input.addEventListener('input', () => {
    if (input.dataset.search === 'calendar') {
      document.querySelectorAll('[data-calendar-search]').forEach(card => {
        card.hidden = !card.dataset.calendarSearch.toLocaleLowerCase().includes(input.value.toLocaleLowerCase());
      });
      document.querySelectorAll('[data-calendar-day]').forEach(day => {
        day.hidden = !day.querySelector('[data-calendar-search]:not([hidden])');
      });
    }
    if (input.dataset.search === 'members') document.querySelectorAll('[data-member-search]').forEach(card => {
      card.hidden = !card.dataset.memberSearch.toLocaleLowerCase().includes(input.value.toLocaleLowerCase());
    });
    document.querySelectorAll(`[data-search-table="${input.dataset.search}"] tbody tr`).forEach(row => {
      row.hidden = !row.textContent.toLocaleLowerCase().includes(input.value.toLocaleLowerCase());
    });
  }));
  const classification = localState.get('flow-teams-classification');
  if (classification) {
    localState.remove('flow-teams-classification');
    try {
      const saved = JSON.parse(classification);
      feedback.textContent = saved.message; feedback.hidden = false;
      if (saved.undo) {
        const undo = document.createElement('button'); undo.className = 'sn-btn'; undo.type = 'button';
        undo.textContent = 'Deshacer'; undo.dataset.isUndo = 'true'; feedback.append(' ',undo);
        undo.addEventListener('click', () => send({action:'job_classification', job_id:saved.job_id,
          state:saved.state, version:saved.version, confirmed:true}, undo, undo));
      }
    } catch (_) { /* Invalid local feedback does not affect stored classifications. */ }
  }
  const savedMessage = localState.get('flow-teams-message');
  if (savedMessage) {
    localState.remove('flow-teams-message');
    showError(savedMessage);
  }
})();
