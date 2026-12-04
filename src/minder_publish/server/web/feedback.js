import {t} from './i18n.js';

// The UI owns its copy. Server diagnostics are never displayed as instructions.
export class RequestError extends Error {
  constructor(problem, status) {
    super('Publish request failed');
    this.problem = problem && typeof problem === 'object' ? problem : {};
    this.status = status;
    this.code = typeof this.problem.code === 'string' ? this.problem.code : undefined;
  }
}

export class FeedbackError extends Error {}

const problemMessages = {
  revision_unavailable: 'The files for this version are no longer stored.',
  content_unavailable: 'The file is no longer stored. Upload a new revision to restore content.',
  publication_exists: 'This link name is already in use.',
  publication_link_changed: 'The current address changed. Review it before saving again.',
  reserved_key: 'This link name is reserved. Choose another name.',
};

export function describeError(error, t, {fallback = 'Could not complete the request.', unauthenticated = false} = {}) {
  if (error instanceof FeedbackError) return error.message;
  if (error?.name === 'AbortError') return t('Upload cancelled.');
  if (error?.status === 401) return t(unauthenticated ? 'Invalid username or password.' : 'Your session expired. Sign in again.');
  if (error?.status === 403) return t('Request rejected. Refresh the page and try again.');
  if (error?.status === 429) return t('Too many attempts. Try again later.');
  if (Object.hasOwn(problemMessages, error?.code)) return t(problemMessages[error.code]);
  if (error instanceof TypeError) return t('The server is unavailable. Check your connection and try again.');
  return t(fallback);
}

export function isUncertainWrite(error) {
  if (error instanceof FeedbackError || error?.name === 'AbortError') return false;
  return !error?.status || error.status === 408 || error.status >= 500;
}

export function showFeedback(target, message, {kind = 'error', scroll = false, dismissible = false, returnFocus, onDismiss} = {}) {
  target.setAttribute('role', kind === 'error' ? 'alert' : 'status');
  target.dataset.feedback = kind;
  target.textContent = message;
  if (dismissible) {
    const document = target.ownerDocument;
    const previous = returnFocus ?? document.activeElement;
    const close = document.createElement('button');
    close.type = 'button';
    close.className = 'feedback-dismiss';
    close.setAttribute('aria-label', t('Dismiss message'));
    close.addEventListener('click', () => {
      const focused = target.contains(document.activeElement);
      const surface = target.closest('dialog, article, section, main') ?? document.body;
      clearFeedback(target);
      onDismiss?.();
      if (!focused) return;
      if (previous?.isConnected && previous !== document.body && !target.contains(previous) &&
          previous.getClientRects().length && !previous.disabled) {
        previous.focus({preventScroll: true});
        return;
      }
      const heading = surface.querySelector('h1, h2, h3, .material-title');
      if (heading) {
        if (!heading.matches('button, a[href], [tabindex]')) heading.tabIndex = -1;
        heading.focus({preventScroll: true});
      }
    });
    target.append(close);
  }
  target.hidden = false;
  if (scroll) target.scrollIntoView({block: 'nearest'});
}

export function clearFeedback(target) {
  target.hidden = true;
  target.textContent = '';
}

export function clearFieldFeedback(input, output) {
  if (output.hidden) return;
  clearFeedback(output);
  input.removeAttribute('aria-invalid');
  const descriptions = (input.getAttribute('aria-describedby') || '').split(/\s+/)
    .filter(id => id && id !== output.id);
  if (descriptions.length) input.setAttribute('aria-describedby', descriptions.join(' '));
  else input.removeAttribute('aria-describedby');
}

export function showFieldFeedback(input, output, message) {
  input.setAttribute('aria-invalid', 'true');
  const descriptions = (input.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean);
  if (!descriptions.includes(output.id)) descriptions.push(output.id);
  input.setAttribute('aria-describedby', descriptions.join(' '));
  showFeedback(output, message);
}
