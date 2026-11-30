(() => {
  const $ = id => document.getElementById(id);
  const form = $('mailing-form'), draft = $('mailing-draft'), send = $('mailing-send');
  const status = $('mailing-status'), contactsStatus = $('mailing-contacts-status');
  const search = $('mailing-search'), list = $('mailing-recipients');
  const fileInput = $('mailing-file-input'), attachmentList = $('mailing-attachment-list');
  const attachmentStatus = $('mailing-attachment-status');
  const files = [];
  const maxAttachmentBytes = 3 * 1024 * 1024;
  const allowedExtensions = new Set(fileInput.accept.split(','));
  const storageKey = 'fieldhouse.mailing.activeCampaign';
  const selected = new Set();
  let contacts = [], sendingEnabled = false, busy = false, loading = false, campaign = null, draftId = null;
  let activeId = sessionStorage.getItem(storageKey);

  async function request(path, method = 'GET', body) {
    const payload = body ? JSON.stringify(body) : undefined;
    if (payload && new TextEncoder().encode(payload).length > 4_400_000) {
      throw new Error('This email is too large to upload. Remove an attachment or select fewer recipients.');
    }
    const response = await window.fieldhouseAuth.fetch(`/api/mailing/staff${path}`, {
      method, body: payload,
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

  function renderAttachments() {
    const names = activeId ? campaign?.attachment_names || [] : files.map(file => file.name);
    attachmentList.replaceChildren(...names.map((name, index) => {
      const item = document.createElement('li');
      const filename = document.createElement('span'); filename.textContent = name;
      item.append(filename);
      if (!activeId) {
        const remove = document.createElement('button');
        remove.type = 'button'; remove.className = 'staff-utility'; remove.textContent = 'Remove';
        remove.setAttribute('aria-label', `Remove ${name}`);
        remove.addEventListener('click', () => {
          files.splice(index, 1);
          draftId = null;
          attachmentStatus.textContent = '';
          renderAttachments();
          $('mailing-attach').focus();
        });
        item.append(remove);
      }
      return item;
    }));
    attachmentList.hidden = !names.length;
  }

  function encodeAttachment(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve({filename: file.name, content_base64: reader.result.split(',')[1]});
      reader.onerror = reader.onabort = () => reject(new Error('An attachment could not be read. Please add it again.'));
      reader.readAsDataURL(file);
    });
  }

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
    files.length = 0;
    attachmentStatus.textContent = '';
    renderAttachments();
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
          renderAttachments();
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
        status.textContent = 'Preparing your email…';
        const attachments = await Promise.all(files.map(encodeAttachment));
        campaign = await request('/campaigns', 'POST', {
          id: draftId, audience: mode, emails: mode === 'all' ? [] : [...selected],
          subject: $('mailing-subject').value.trim(), message: $('mailing-message').value.trim(),
          attachments,
        });
        const fileCount = attachments.length;
        const withFiles = fileCount ? ` with ${fileCount} ${fileCount === 1 ? 'attachment' : 'attachments'}` : '';
        if (!window.confirm(`Send “${campaign.subject}” to ${campaign.total} ${campaign.total === 1 ? 'recipient' : 'recipients'}${withFiles}?`)) {
          draftId = null;
          status.textContent = 'Send canceled.';
          return;
        }
        activeId = campaign.id;
        sessionStorage.setItem(storageKey, activeId);
        renderAttachments();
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

  $('mailing-attach').addEventListener('click', () => fileInput.click());
  fileInput.addEventListener('change', () => {
    const chosen = [...fileInput.files];
    fileInput.value = '';
    const combined = [...files, ...chosen];
    if (combined.length > 5 || combined.reduce((bytes, file) => bytes + file.size, 0) > maxAttachmentBytes) {
      attachmentStatus.textContent = 'Choose up to 5 files with a combined size of 3 MB or less.';
      return;
    }
    if (chosen.some(file => !file.size || !allowedExtensions.has(file.name.slice(file.name.lastIndexOf('.')).toLowerCase()))) {
      attachmentStatus.textContent = 'Choose nonempty images, PDFs, or supported Office documents.';
      return;
    }
    files.push(...chosen);
    draftId = null;
    attachmentStatus.textContent = '';
    renderAttachments();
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
