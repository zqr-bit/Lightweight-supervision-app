// Calculator lives on the server. Drafts store only the choice, never a stale preview.
(function () {
  const fields = {
    weekly: ['weekday', 'time'], monthly: ['day', 'time'],
    quarterly: ['quarter_month', 'day', 'time'], yearly: ['month', 'day', 'time'],
    deadline: []
  };
  const requests = new Map();
  function preview(data) {
    const key = JSON.stringify(data);
    if (!requests.has(key)) {
      requests.set(key, DB.api('POST', '/api/v1/reminder-preview', data)
        .finally(() => requests.delete(key)));
    }
    return requests.get(key);
  }
  function picker(root, item, defaults, changed, taskId) {
    root.innerHTML = `
      <details class="frequency-box">
        <summary><b>催报频率</b><span class="frequency-label"></span><span class="frequency-toggle"></span></summary>
        <div class="frequency-form">
          <label class="field field-full"><span>催报方式</span>
            <select class="select" data-freq="period">
              <option value="">跟随系统默认</option>
              <option value="weekly">每周</option><option value="monthly">每月</option>
              <option value="quarterly">每季度</option><option value="yearly">每年</option>
              <option value="deadline">仅到期提醒</option>
            </select>
          </label>
          <label class="field"><span>星期</span><select class="select" data-freq="weekday"></select></label>
          <label class="field"><span>季度月份</span>
            <select class="select" data-freq="quarter_month">
              <option value="1">第一个月</option><option value="2">第二个月</option><option value="3">第三个月</option>
            </select>
          </label>
          <label class="field"><span>月份</span><select class="select" data-freq="month"></select></label>
          <label class="field"><span>日期</span><select class="select" data-freq="day"></select></label>
          <label class="field"><span>提醒时间</span><input class="input" type="time" data-freq="time"></label>
        </div>
      </details>
      <div class="frequency-plan" aria-live="polite">
        <div class="frequency-next"></div><div class="frequency-hint"></div><div class="frequency-alerts"></div>
      </div>`;
    const field = name => root.querySelector('[data-freq="'+name+'"]');
    const label = root.querySelector('.frequency-label'), period = field('period');
    const next = root.querySelector('.frequency-next'), hint = root.querySelector('.frequency-hint');
    const alerts = root.querySelector('.frequency-alerts');
    Array.from('一二三四五六日').forEach((d,i) => field('weekday').add(new Option('周'+d,i+1)));
    for (let i=1;i<=12;i++) field('month').add(new Option(i+' 月',i));
    for (let i=1;i<=31;i++) field('day').add(new Option(i+' 日',i));

    const useDefault = taskId ? '采用当前类型默认' : '跟随系统默认';
    const controls = Array.from(root.querySelectorAll('[data-freq]')).filter(input=>input!==period);
    let sequence = 0, result, lastSignature;
    function sync(rule) {
      const chosen = item.frequency;
      period.value = chosen?.period || '';
      controls.forEach(input => {
        const name = input.dataset.freq;
        input.parentElement.hidden = !(fields[period.value] || []).includes(name);
        input.value = chosen?.[name] ?? rule?.[name] ?? (name==='time' ? '09:00' : 1);
      });
    }
    function signature() {
      return JSON.stringify([item.type_id,item.due_on,item.frequency]);
    }
    async function refresh(force=false) {
      if (lastSignature===signature() && !force) return result;
      const ticket = ++sequence;
      lastSignature = signature();
      result = null;
      root.dataset.error = '';
      root.hidden = !item.type_id;
      if (!item.type_id) return null;
      const rule = defaults(item.type_id);
      sync(rule);
      label.textContent = item.frequency ? '本事项自定义' : useDefault;
      period.options[0].textContent = useDefault;
      hint.textContent = alerts.textContent = '';
      next.textContent = '正在核对计划…';
      if (item.frequency && item.frequency.period !== 'deadline' && !item.frequency.time) {
        root.dataset.error = next.textContent = '请填写提醒时间';
        return null;
      }
      try {
        const value = await preview({type_id:Number(item.type_id), due_on:item.due_on || null,
          frequency:item.frequency || null, task_id:taskId});
        if (ticket!==sequence) return null;
        if (!value?.label) throw new Error('未取得提醒规则，请重试');
        result = value;
        if (!item.frequency) sync(value.default_rule);
        period.options[0].textContent = useDefault+' · '+value.default_label;
        label.textContent = (item.frequency ? '本事项自定义' : useDefault)+' · '+value.label;
        next.textContent = value.next_text;
        hint.textContent = value.hint || '';
        alerts.textContent = item.frequency?.period==='deadline' || value.rule.period==='deadline' || taskId
          ? value.alerts : '';
        return value;
      } catch (err) {
        if (ticket!==sequence) return null;
        root.dataset.error = next.textContent = err.message || '暂时无法核对计划，请重试';
        return null;
      }
    }
    function edit() {
      const choice = period.value;
      if (!choice) item.frequency = null;
      else {
        const value = {period:choice};
        fields[choice].forEach(name=>{
          value[name] = name==='time' ? field(name).value : Number(field(name).value);
        });
        item.frequency = value;
      }
      refresh();
      changed();
    }
    root.addEventListener('change',edit);
    // Persist a partially edited time before a window switch.
    field('time').addEventListener('input',edit);
    sync(defaults(item.type_id));
    refresh();
    return {refresh, get result(){return result;}};
  }
  window.Frequency = {picker};
})();
