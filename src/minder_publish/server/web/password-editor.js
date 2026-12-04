/* Draft passwords stay in the current owner form until it is explicitly submitted. */
import { showFeedback } from './feedback.js';
import { copyOwnerSecret } from './secret-copy.js';

const mounted = new WeakSet();
const passwordAlphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_';

export function passwordEditorControl({name,required=false,help,t,escape,copyIcon='',maxLength=256}) {
  const label=key=>escape(t(key));
  const mark=copyIcon||'<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V4H4v12h4"/></svg>';
  return `<div class="password-editor" data-password-editor><div class="password-input-row"><input id="${escape(name)}" name="password" type="password" autocomplete="new-password" maxlength="${Number(maxLength)}" data-draft-password aria-describedby="${escape(name)}-help" ${required?'required':''}><button type="button" class="icon-button" data-copy-draft-password aria-label="${label('Copy entered password')}" data-tooltip="${label('Copy entered password')}" disabled>${mark}</button></div><div class="password-editor-actions"><button type="button" data-toggle-password aria-pressed="false">${label('Show password')}</button><button type="button" data-generate-password>${label('Generate strong password')}</button><small id="${escape(name)}-help">${label(help)}</small></div><small data-password-editor-status role="status"></small><div class="password-manual-copy" data-draft-password-fallback hidden><label for="${escape(name)}-copy">${label('Copy entered password manually')}</label><textarea id="${escape(name)}-copy" readonly autocomplete="off" spellcheck="false" class="secret" data-draft-password-copy></textarea><button type="button" data-hide-draft-password>${label('Hide password')}</button></div></div>`;
}

export function generatePublicationPassword(random = globalThis.crypto) {
  if (typeof random?.getRandomValues !== 'function') throw new Error('Secure random generation is unavailable.');
  const bytes = random.getRandomValues(new Uint8Array(24));
  // All 64 symbols have four equally likely byte values: 24 * 6 = 144 random bits.
  return Array.from(bytes, value => passwordAlphabet[value & 63]).join('');
}

export function clearPasswordEditors(root, t) {
  root.querySelectorAll('[data-draft-password], [data-draft-password-copy]').forEach(input => { input.value = ''; if (input.hasAttribute('data-draft-password')) input.type = 'password'; });
  root.querySelectorAll('[data-toggle-password]').forEach(button => { button.setAttribute('aria-pressed', 'false'); if (t) button.textContent = t('Show password'); });
  root.querySelectorAll('[data-draft-password-fallback]').forEach(panel => { panel.hidden = true; });
  root.querySelectorAll('[data-copy-draft-password]').forEach(button => { button.disabled = true; });
  root.querySelectorAll('[data-password-editor-status]').forEach(status => { status.textContent = ''; });
}

export function mountPasswordEditors({root,getSession,getDialogEpoch,t,onError}) {
  root.querySelectorAll('[data-password-editor]').forEach(editor => {
    if (mounted.has(editor)) return;
    mounted.add(editor);
    const input = editor.querySelector('[data-draft-password]');
    const copy = editor.querySelector('[data-copy-draft-password]');
    const generate = editor.querySelector('[data-generate-password]');
    const toggle = editor.querySelector('[data-toggle-password]');
    toggle.addEventListener('click', () => {
      const shown = input.type === 'password';
      input.type = shown ? 'text' : 'password';
      toggle.textContent = t(shown ? 'Hide password' : 'Show password');
      toggle.setAttribute('aria-pressed', String(shown));
    });
    const status = editor.querySelector('[data-password-editor-status]');
    const panel = editor.querySelector('[data-draft-password-fallback]');
    const manual = editor.querySelector('[data-draft-password-copy]');
    const isCurrent = () => !!getSession()?.authenticated && root.open && root.contains(editor) && !input.disabled;
    const hideCopy = () => { manual.value = ''; panel.hidden = true; };
    const update = () => { hideCopy(); copy.disabled = !input.value; status.textContent = ''; };
    input.addEventListener('input', update);
    input.addEventListener('change', update);
    editor.querySelector('[data-hide-draft-password]').addEventListener('click', () => { hideCopy(); input.focus(); });
    generate.addEventListener('click', () => {
      if (!isCurrent()) return;
      try {
        input.value = generatePublicationPassword();
        input.dispatchEvent(new Event('input', {bubbles:true}));
        status.textContent = t('Strong password generated. Save or publish to apply it.');
      } catch {
        showFeedback(status, t('Secure password generation is unavailable. Enter a password manually.'));
      }
    });
    copy.addEventListener('click', async () => {
      if (!isCurrent() || !input.value) return;
      let password = input.value;
      const session = getSession(), epoch = getDialogEpoch();
      const isCopyCurrent = () => isCurrent() && getSession() === session && getDialogEpoch() === epoch;
      copy.disabled = true;
      try {
        await copyOwnerSecret({
          load:() => ({password}),
          isCurrent:() => isCopyCurrent() && input.value === password,
          write:value => navigator.clipboard.writeText(value),
          onCopied: () => { status.textContent = t('Entered password copied.'); },
          fallback:value => { panel.hidden = false; manual.value = value; manual.focus(); manual.select(); }
        });
      } catch(error) {
        if (isCopyCurrent()) onError(error);
      } finally {
        if (isCopyCurrent()) copy.disabled = !input.value;
        password = '';
      }
    });
    update();
  });
}
