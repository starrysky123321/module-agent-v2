const choices = ["LLM Agent", "RAG", "RAG 评测", "Code Generation", "Multimodal", "Reinforcement Learning", "Distributed Systems", "Evaluation & Benchmarks"];
const listFields = ["research_topics", "keywords", "excluded_keywords", "preferred_venues"];
const checkboxFields = ["digest_enabled", "include_preprints", "require_code", "personalization_enabled"];
const textFields = ["occupation", "education", "current_research", "timezone"];

const splitTerms = (value) => [...new Set(value.split(/[,，\n]/).map((term) => term.trim()).filter(Boolean))];

export function readResearchProfile(form) {
  const fields = form.elements;
  const profile = {};
  for (const key of listFields) if (fields[key]) profile[key] = splitTerms(fields[key].value);
  for (const key of textFields) if (fields[key]) profile[key] = fields[key].value.trim();
  for (const key of checkboxFields) if (fields[key]) profile[key] = fields[key].checked;
  return profile;
}

export function fillResearchProfile(form, profile) {
  const fields = form.elements;
  for (const key of listFields) if (fields[key]) fields[key].value = (profile[key] || []).join("，");
  for (const key of textFields) if (fields[key]) fields[key].value = profile[key] || "";
  for (const key of checkboxFields) if (fields[key]) fields[key].checked = Boolean(profile[key]);
  fields.research_topics.dispatchEvent(new Event("input"));
}

export function addTopicOptions(form) {
  const container = form.querySelector("[data-topic-options]");
  const input = form.elements.research_topics;
  if (!container || !input) return;
  const buttons = choices.map((topic) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "topic-chip";
    button.textContent = topic;
    button.addEventListener("click", () => {
      const terms = splitTerms(input.value);
      const selected = terms.some((term) => term.toLowerCase() === topic.toLowerCase());
      input.value = (selected ? terms.filter((term) => term.toLowerCase() !== topic.toLowerCase()) : [...terms, topic]).join("，");
      input.dispatchEvent(new Event("input"));
    });
    return button;
  });
  container.replaceChildren(...buttons);
  const sync = () => {
    const terms = splitTerms(input.value).map((term) => term.toLowerCase());
    buttons.forEach((button) => button.setAttribute("aria-pressed", String(terms.includes(button.textContent.toLowerCase()))));
  };
  input.addEventListener("input", sync);
  sync();
}
