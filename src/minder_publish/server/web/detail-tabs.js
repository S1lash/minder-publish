export function mountDetailTabs({root, onSelect = () => {}, validationForm}) {
  const tabs = [...root.querySelectorAll('[role="tablist"] > [role="tab"]')];
  const body = root.querySelector('.dialog-body');
  const panels = tabs.map(tab => root.querySelector(`#${tab.getAttribute('aria-controls')}`));

  function select(id, {focus = false} = {}) {
    const index = tabs.findIndex(tab => tab.id === id);
    if (index === -1) return;
    for (const [position, tab] of tabs.entries()) {
      const selected = position === index;
      tab.setAttribute('aria-selected', String(selected));
      tab.tabIndex = selected ? 0 : -1;
      panels[position].hidden = !selected;
    }
    body.scrollTop = 0;
    if (focus) tabs[index].focus();
    onSelect(tabs[index]);
  }

  for (const [index, tab] of tabs.entries()) {
    tab.addEventListener('click', () => select(tab.id));
    tab.addEventListener('keydown', event => {
      const last = tabs.length - 1;
      const position = {
        ArrowLeft: index === 0 ? last : index - 1,
        ArrowRight: index === last ? 0 : index + 1,
        Home: 0,
        End: last,
      }[event.key];
      if (position === undefined) return;
      event.preventDefault();
      select(tabs[position].id, {focus: true});
    });
  }

  validationForm?.addEventListener('invalid', event => {
    if (event.target !== validationForm.querySelector(':invalid')) return;
    const pane = event.target.closest('[role="tabpanel"]');
    if (pane?.hidden) select(pane.getAttribute('aria-labelledby'));
  }, true);

  return {select};
}
