(() => {
  const $ = id => document.getElementById(id);
  const form = $('mailing-form'), draft = $('mailing-draft'), send = $('mailing-send');
  const status = $('mailing-status'), contactsStatus = $('mailing-contacts-status');
  const search = $('mailing-search'), list = $('mailing-recipients');
  const storageKey = 'fieldhouse.mailing.activeCampaign';
  const selected = new Set();
  let contacts = [], sendingEnabled = false, busy = false, loading = false, campaign = null, draftId = null;
  let activeId = sessionStorage.getItem(storageKey);

  async function request(path, method = 'GET', body) {
    const response = await window.fieldhouseAuth.fetch(`/api/mailing/staff${path}`, {
      method, body: body ? JSON.stringify(body) : undefined,
    });
    if (response.status === 401) location.replace('/account?next=admin');
    if (response.status === 403) location.replace('/account');
    const result = await response.json().catch(() => null);
    if (!response.ok) {
      const error = new Error(typeof result?.detail === 'string' ? result.detail : 'Could not complete this email request.');
      error.status = response.status;
      throw error;
    }
    return result;
  }

  const audience = () => form.querySelector('[name="mailing-audience"]:checked').value;
  const eligibleCount = () => contacts.filter(contact => !contact.unsubscribed).length;

  function updateSend() {
    const count = audience() === 'all' ? eligibleCount() : selected.size;
    $('mailing-selection').textContent = `${count} ${count === 1 ? 'recipient' : 'recipients'}`;
    draft.disabled = busy || Boolean(activeId);
    send.textContent = activeId ? 'Resume send' : 'Review and send';
    send.disabled = busy || !sendingEnabled || (!activeId && !count);
    $('mailing-close-send').hidden = !activeId;
    $('mailing-close-send').disabled = busy;
  }

  function renderContacts() {
    const query = search.value.trim().toLowerCase();
    const all = audience() === 'all';
    const filtered = contacts.filter(contact => contact.email.includes(query) || contact.name?.toLowerCase().includes(query));
    list.replaceChildren(...filtered.map(contact => {
      const label = document.createElement('label');
      label.className = 'mailing-recipient';
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.checked = !contact.unsubscribed && (all || selected.has(contact.email));
      input.disabled = all || contact.unsubscribed || Boolean(activeId) || busy;
      input.addEventListener('change', () => {
        if (input.checked) selected.add(contact.email);
        else selected.delete(contact.email);
        draftId = null;
        updateSend();
      });
      const details = document.createElement('span');
      details.className = 'mailing-recipient-details';
      if (contact.name) {
        const name = document.createElement('strong'); name.textContent = contact.name;
        details.append(name);
      }
      const email = document.createElement(contact.name ? 'small' : 'span'); email.textContent = contact.email;
      email.className = 'mailing-recipient-email';
      details.append(email);
      if (contact.unsubscribed) {
        const note = document.createElement('small'); note.className = 'mailing-recipient-opt-out';
        note.textContent = 'Unsubscribed'; details.append(note);
      }
      label.append(input, details);
      return label;
    }));
    contactsStatus.textContent = query ? `${filtered.length} matching addresses` : `${contacts.length} signup addresses`;
    updateSend();
  }

  function describeProgress(current) {
    const skipped = current.skipped ? ` ${current.skipped} unsubscribed and skipped.` : '';
    const rejected = current.rejected ? ` ${current.rejected} rejected.` : '';
    const unconfirmed = current.unconfirmed ? ` ${current.unconfirmed} unconfirmed and held for review.` : '';
    return `${current.accepted} of ${current.total} accepted for delivery.${skipped}${rejected}${unconfirmed}`;
  }

  function finishCampaign() {
    activeId = null;
    campaign = null;
    draftId = null;
    sessionStorage.removeItem(storageKey);
    form.reset();
    selected.clear();
  }

  async function load() {
    if (loading || busy) return;
    loading = true;
    contactsStatus.textContent = 'Loading signup recipients…';
    try {
      const result = await request('/contacts');
      contacts = result.contacts;
      sendingEnabled = result.sending_enabled;
      const eligible = new Set(contacts.filter(contact => !contact.unsubscribed).map(contact => contact.email));
      for (const email of selected) if (!eligible.has(email)) selected.delete(email);
      if (activeId) {
        try {
          campaign = await request(`/campaigns/${activeId}`);
          status.textContent = `“${campaign.subject}” — ${describeProgress(campaign)}`;
          if (campaign.next_batch === null) finishCampaign();
        } catch (error) {
          if (error.status === 404) finishCampaign();
          else status.textContent = error.message;
        }
      } else if (!sendingEnabled) {
        status.textContent = 'Email sending requires SMTP and a mailing signing key.';
      }
      renderContacts();
    } catch (error) {
      contactsStatus.textContent = error.message;
    } finally {
      loading = false;
    }
  }

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (send.disabled) return;
    const mode = audience();
    busy = true;
    renderContacts();
    try {
      if (!activeId) {
        draftId ??= crypto.randomUUID();
        status.textContent = 'Preparing the recipient list…';
        campaign = await request('/campaigns', 'POST', {
          id: draftId, audience: mode, emails: mode === 'all' ? [] : [...selected],
          subject: $('mailing-subject').value.trim(), message: $('mailing-message').value.trim(),
        });
        if (!window.confirm(`Send “${campaign.subject}” to ${campaign.total} ${campaign.total === 1 ? 'recipient' : 'recipients'}?`)) {
          draftId = null;
          status.textContent = 'Send canceled.';
          return;
        }
        activeId = campaign.id;
        sessionStorage.setItem(storageKey, activeId);
      }
      campaign ??= await request(`/campaigns/${activeId}`);
      while (campaign.next_batch !== null) {
        status.textContent = `Sending… ${describeProgress(campaign)}`;
        campaign = await request(`/campaigns/${activeId}/batch/${campaign.next_batch}`, 'POST');
      }
      status.textContent = describeProgress(campaign);
      finishCampaign();
    } catch (error) {
      status.textContent = activeId && campaign ? `${describeProgress(campaign)} ${error.message}` : error.message;
    } finally {
      busy = false;
      renderContacts();
    }
  });

  $('mailing-close-send').addEventListener('click', () => {
    if (!window.confirm('Close this send and stop sending the remaining batches?')) return;
    finishCampaign();
    status.textContent = 'Send closed.';
    renderContacts();
  });

  search.addEventListener('input', renderContacts);
  form.addEventListener('change', event => {
    if (event.target.name === 'mailing-audience') renderContacts();
  });
  form.addEventListener('input', () => { if (!activeId) draftId = null; });
  window.addEventListener('fieldhouse:mailing-open', load);
})();
