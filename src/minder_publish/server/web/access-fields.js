import {passwordEditorControl} from './password-editor.js';

export function expiryDurationSeconds(amount, unit) {
  return Number(amount) * (unit === 'days' ? 86_400 : 3_600);
}

// The access and password controls are shared by materials and applications.
export function accessFields({prefix, access, hasPassword, hint, hintLimit, field, select, t, escape, copyIcon, passwordHelp, passwordCopy = '', passwordLabel = 'New publication password', passwordMaxLength = 256}) {
  const passwordId = `${prefix}password`;
  const hintId = `${prefix}hint`;
  return `${field(`${prefix}access`, 'Access', select(`${prefix}access`, [
    ['private', 'Only me'], ['link', 'Anyone with the link'], ['password', 'Password-protected'],
  ], access).replace(`name="${prefix}access"`, 'name="access"'))}
    <div data-password>
      ${field(passwordId, passwordLabel, passwordEditorControl({name: passwordId, required: !hasPassword, help: passwordHelp, t, escape, copyIcon, maxLength: passwordMaxLength}))}
      ${passwordCopy}
      ${field(hintId, 'Password hint (public)', `<input id="${escape(hintId)}" name="password_hint" maxlength="${Number(hintLimit)}" value="${escape(hint || '')}">`, 'Shown before the password is entered. Do not include passwords or secrets.')}
    </div>`;
}

export function expiryFields({mode, prefix, maxDays, maxHours, field, select, escape}) {
  const initial = mode === 'keep' ? 'keep' : mode === 'default' ? 'default' : 'hours';
  const choices = [
    ...(mode === 'keep' ? [['keep', 'Keep current expiry']] : mode === 'default' ? [['default', 'Use default']] : []),
    ['never', 'No expiry'], ['days', 'After a number of days'], ['hours', 'After a number of hours'],
  ];
  const makeSelect = select(`${prefix}expiry`, choices, initial).replace(`name="${prefix}expiry"`, 'name="expiry"');
  const number = (unit, value, max) => `<input id="${escape(prefix + unit)}" name="expiry_${unit}" type="number" min="0.000001" step="any" value="${value}"${max == null ? '' : ` max="${Number(max)}"`} required>`;
  return `${field(`${prefix}expiry`, 'Expiry', makeSelect)}<div data-expiry-days>${field(`${prefix}days`, 'Days', number('days', 7, maxDays))}</div><div data-expiry-hours>${field(`${prefix}hours`, 'Hours', number('hours', 24, maxHours))}</div>`;
}
