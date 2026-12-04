/* Layout shared by materials and hosted applications in the owner Library. */
export function overviewLink({access, status, expiry, address, actions = '', openActions = '', t, escape}) {
  const label = key => escape(t(key));
  return `<section class="publication-overview-link">
    <h3>${label('Link')}</h3>
    <div class="material-glance">
      <div class="material-glance-field"><small>${label('Access')}</small>${access}</div>
      <div class="material-glance-field"><small>${label('Link status')}</small><strong data-material-status>${escape(status)}</strong></div>
      <div class="material-glance-field"><small>${label('Expiry')}</small><strong>${escape(expiry)}</strong></div>
    </div>
    ${address ? `<p class="publication-link-address"><a href="${escape(address)}" target="_blank" rel="noopener noreferrer" data-material-address>${escape(address)}</a></p>` : ''}
    <div class="material-operation-links" data-overview-link-actions>${actions}</div>
    <div class="material-operation-links" data-overview-open-actions>${openActions}</div>
  </section>`;
}

export function overviewFields({prefix, title, description, limits, t, escape}) {
  const label = key => escape(t(key));
  return `<div class="publication-overview-fields">
    <div class="form-field">
      <label for="${prefix}-title">${label('Title')}</label>
      <input id="${prefix}-title" name="title" value="${escape(title ?? '')}" maxlength="${limits.title_characters}" required>
    </div>
    <div class="form-field">
      <label for="${prefix}-summary">${label('Description')}</label>
      <textarea id="${prefix}-summary" name="summary" maxlength="${limits.summary_characters}">${escape(description ?? '')}</textarea>
      <small>${label('Optional')}</small>
    </div>
  </div>`;
}
