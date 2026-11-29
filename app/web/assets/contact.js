const form = document.querySelector('#contact-form');
const status = document.querySelector('#contact-status');
const challenge = document.querySelector('#contact-turnstile');
const button = form.querySelector('button[type="submit"]');
let widgetId;
let widgetFailed = false;
form.addEventListener('submit', async (event) => {
  event.preventDefault();
  if (button.disabled) return;
  const data = Object.fromEntries(new FormData(form));
  for (const key of Object.keys(data)) data[key] = data[key].trim();
  if (challenge && !data.turnstile_token) {
    status.textContent = widgetId == null || widgetFailed
      ? 'Spam verification couldn’t load. Please reload the page or email us directly.'
      : 'Please wait for spam verification to finish, then send your message.';
    return;
  }
  if (Object.entries(data).some(([key, value]) => key !== 'turnstile_token' && !value)) {
    status.textContent = 'Please fill in all fields.';
    return;
  }
  button.disabled = true;
  form.setAttribute('aria-busy', 'true');
  status.textContent = 'Sending your message…';
  try {
    const response = await fetch('/api/contact-messages', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data), signal: AbortSignal.timeout(15000),
    });
    const result = await response.json();
    if (!response.ok) {
      if (response.status === 422) {
        status.textContent = 'Please check your email and phone number, and make sure all fields are filled in.';
      } else {
        status.textContent = typeof result.detail === 'string' ? result.detail
          : 'We couldn’t save your message. Please try again or email us directly.';
      }
      return;
    }
    status.textContent = result.message;
    form.reset();
  } catch {
    status.textContent = 'We couldn’t confirm delivery. Please try again or email us directly.';
  } finally {
    button.disabled = false;
    form.removeAttribute('aria-busy');
    if (widgetId != null) window.turnstile.reset(widgetId);
  }
});
button.disabled = false;

if (challenge) {
  window.onContactTurnstileLoad = () => {
    widgetId = window.turnstile.render(challenge, {
      sitekey: challenge.dataset.sitekey,
      action: 'contact',
      size: challenge.clientWidth < 300 ? 'compact' : 'flexible',
      appearance: 'interaction-only',
      'response-field-name': 'turnstile_token',
      callback: () => { widgetFailed = false; },
      'error-callback': () => { widgetFailed = true; },
    });
  };
}
