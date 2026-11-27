import React, { useId, useState } from "react";

/** 当前问题独占输入区的选择状态，question_id 变化时由调用方重新挂载。 */
export default function ReviewQuestion({ question, disabled, hasText, onContinue, onCancel, position, count, onPrevious, onNext }) {
  const groupId = useId();
  const [customText, setCustomText] = useState("");
  const [customOnly, setCustomOnly] = useState(false);
  const [selected, setSelected] = useState(() => {
    const valid = new Set(question.options.map(option => option.id));
    const recommended = (question.recommended_ids || []).filter(id => valid.has(id));
    return question.multiple ? recommended : recommended.slice(0, 1);
  });

  function select(id) {
    setCustomOnly(false);
    setSelected(current => question.multiple
      ? current.includes(id) ? current.filter(value => value !== id) : [...current, id]
      : [id]);
  }

  return <section className="review-input-question" aria-label="待回答的问题">
    <fieldset disabled={disabled}>
      <legend>{question.title}</legend>
      {count > 1 && <nav aria-label="选择问题" className="review-question-navigation">
        <button type="button" disabled={position === 0} onClick={onPrevious}>上一项</button>
        <span>第 {position + 1} / {count} 项</span>
        <button type="button" disabled={position === count - 1} onClick={onNext}>下一项</button>
      </nav>}
      <div className="review-question-options">
        {question.options.map(option => <label key={option.id} className={selected.includes(option.id) ? "is-selected" : ""}>
          <input type={question.multiple ? "checkbox" : "radio"} name={groupId} value={option.id}
            checked={selected.includes(option.id)} onChange={() => select(option.id)} />
          <span><strong>{option.label}</strong>{option.description && <small>{option.description}</small>}</span>
        </label>)}
      </div>
      <label className="review-question-custom"><input type="radio" name={`${groupId}-custom`}
        checked={customOnly} onChange={() => { setCustomOnly(true); setSelected([]); }} />自定义输入</label>
      <textarea aria-label="自定义回答或补充信息" placeholder="填写自定义回答，或补充所选选项…"
        value={customText} onChange={event => setCustomText(event.target.value)} rows={2} maxLength={4000}
        onKeyDown={event => {
          if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing && event.keyCode !== 229) {
            event.preventDefault();
            if (selected.length || customText.trim()) onContinue(selected, customText);
          }
        }} />
      <p className="review-question-hint">等待回答期间，助手已暂停。可选一项并补充，也可只填自定义回答。</p>
      <div className="review-question-actions">
        <button type="button" onClick={onCancel}>取消后续操作</button>
        <button type="button" className="primary-button" disabled={!selected.length && !customText.trim()}
          onClick={() => onContinue(selected, customText)}>继续</button>
      </div>
    </fieldset>
  </section>;
}
