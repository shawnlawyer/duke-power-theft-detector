(() => {
  const months = ['January','February','March','April','May','June','July','August','September','October','November','December'];
  const ordinal = n => `${n}${n % 100 >= 11 && n % 100 <= 13 ? 'th' : ({1:'st',2:'nd',3:'rd'}[n % 10] || 'th')}`;
  const date = value => {
    const text = String(value || '');
    const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(text);
    if (!match || !months[Number(match[2])-1]) return text;
    return `${months[Number(match[2])-1]} ${ordinal(Number(match[3]))}, ${match[1]}`;
  };
  const datetime = value => {
    const text = String(value || '');
    const match = /^\d{4}-\d{2}-\d{2}[T ](\d{2}):(\d{2})/.exec(text);
    return match ? `${date(text)} at ${Number(match[1]) % 12 || 12}:${match[2]} ${Number(match[1]) < 12 ? 'a.m.' : 'p.m.'}` : date(text);
  };
  window.hewDates = {date, datetime};
})();
