import { useState, type FormEvent, type KeyboardEvent } from 'react'

import { createJob } from '../api/client'
import type { Job } from '../api/types'
import { ArrowIcon } from './Icons'

const MIN_LENGTH = 3
const MAX_LENGTH = 5000

const EXAMPLES = [
  'How many active employees are in each department?',
  'What is the average salary per country, highest first?',
  'Which manager has the most direct reports?',
  'How many people were hired each year since 2020?',
]

interface Props {
  onCreated: (job: Job) => void
  showExamples: boolean
}

export function QuestionForm({ onCreated, showExamples }: Props) {
  const [question, setQuestion] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const trimmed = question.trim()
  const canSubmit = trimmed.length >= MIN_LENGTH && trimmed.length <= MAX_LENGTH && !submitting

  async function submit(text: string) {
    setSubmitting(true)
    setError(null)

    try {
      const job = await createJob(text)
      setQuestion('')
      onCreated(job)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not submit the question')
    } finally {
      setSubmitting(false)
    }
  }

  function onSubmit(event: FormEvent) {
    event.preventDefault()
    if (canSubmit) void submit(trimmed)
  }

  function onKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    // Enter submits; Shift+Enter adds a line break
    if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault()
      if (canSubmit) void submit(trimmed)
    }
  }

  return (
    <section className="ask" aria-label="Ask a question">
      <form className="ask-form" onSubmit={onSubmit}>
        <label htmlFor="question" className="visually-hidden">
          Your question
        </label>
        <textarea
          id="question"
          className="ask-input"
          placeholder="Ask a question about the employee data…"
          rows={2}
          maxLength={MAX_LENGTH}
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
          onKeyDown={onKeyDown}
          disabled={submitting}
        />
        <button
          type="submit"
          className="button button-primary ask-submit"
          disabled={!canSubmit}
          aria-label="Ask"
        >
          {submitting ? 'Asking…' : 'Ask'}
          {!submitting && <ArrowIcon />}
        </button>
      </form>

      <p className="ask-hint">
        Press <kbd>Enter</kbd> to ask, <kbd>Shift</kbd> + <kbd>Enter</kbd> for a new line.
      </p>

      {error && (
        <p className="ask-error" role="alert">
          {error}
        </p>
      )}

      {showExamples && (
        <div className="examples">
          <p className="examples-title">Try one of these</p>
          <ul className="examples-list">
            {EXAMPLES.map((example) => (
              <li key={example}>
                <button
                  type="button"
                  className="example"
                  disabled={submitting}
                  onClick={() => void submit(example)}
                >
                  {example}
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  )
}
