/* No dependencies. The full publication list remains accessible without JS. */
(function () {
  'use strict';
  const root = document.getElementById('publication-list');
  if (!root) return;
  const panel = document.getElementById('publication-filters');
  if (!panel) return;
  const controls = {};
  ['search', 'topic', 'year', 'type', 'person'].forEach(key => {
    controls[key] = document.getElementById('pub-' + key);
  });
  const normalize = value => String(value).normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
  const people = new Map(), years = new Set(), types = new Set();
  const works = Array.from(root.querySelectorAll('.orcid-work'), element => {
    const authors = Array.from(element.querySelectorAll('.publication-researcher'), link => {
      people.set(link.dataset.orcid, link.textContent.trim());
      return link.dataset.orcid;
    });
    const { year, type, topics } = element.dataset;
    years.add(year); types.add(type);
    return {element, authors, year, type, topics: topics.split(' ').filter(Boolean), text: normalize(element.textContent)};
  });
  const addOption = (select, value, label) => select.add(new Option(label, value));
  Array.from(years).sort((a, b) => (Number(b) || 0) - (Number(a) || 0)).forEach(year => addOption(controls.year, year, year));
  Array.from(types).sort().forEach(type => addOption(controls.type, type, type.replace(/-/g, ' ').replace(/^./, c => c.toUpperCase())));
  Array.from(people).sort((a, b) => a[1].localeCompare(b[1])).forEach(([id, name]) => addOption(controls.person, id, name));
  const headings = Array.from(root.querySelectorAll('.publication-year'));
  const params = new URLSearchParams(location.search);
  Object.keys(controls).forEach(key => {
    const value = params.get(key === 'search' ? 'q' : key) || '';
    if (key === 'search' || Array.from(controls[key].options).some(option => option.value === value)) controls[key].value = value;
  });
  function update(syncUrl) {
    const terms = normalize(controls.search.value.trim()).split(/\s+/).filter(Boolean);
    const topic = controls.topic.value, year = controls.year.value, type = controls.type.value, person = controls.person.value;
    const visibleYears = new Set();
    let count = 0;
    works.forEach(work => {
      const matches = (!topic || (topic === 'unclassified' ? !work.topics.length : work.topics.includes(topic))) &&
        (!year || work.year === year) && (!type || work.type === type) && (!person || work.authors.includes(person)) &&
        terms.every(term => work.text.includes(term));
      work.element.hidden = !matches;
      if (matches) { count++; visibleYears.add(work.year); }
    });
    headings.forEach(heading => { heading.hidden = !visibleYears.has(heading.dataset.year); });
    document.getElementById('pub-count').textContent = count + ' of ' + works.length + ' publications' + (count ? '' : ' — no matching publications.');
    if (syncUrl) {
      const url = new URL(location.href);
      Object.keys(controls).forEach(key => {
        const name = key === 'search' ? 'q' : key;
        if (controls[key].value) url.searchParams.set(name, controls[key].value);
        else url.searchParams.delete(name);
      });
      history.replaceState(null, '', url.href);
    }
  }
  Object.keys(controls).forEach(key => controls[key].addEventListener(key === 'search' ? 'input' : 'change', () => update(true)));
  document.getElementById('pub-reset').addEventListener('click', () => {
    Object.values(controls).forEach(control => { control.value = ''; }); update(true);
  });
  panel.hidden = false;
  update(false);
})();
