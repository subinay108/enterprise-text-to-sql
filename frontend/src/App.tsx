import { useEffect, useState } from 'react'

import { DatabaseIcon, PlusIcon } from './components/Icons'
import { JobList } from './components/JobList'
import { JobView } from './components/JobView'
import { QuestionForm } from './components/QuestionForm'

// The selected job lives in the URL (?job=…) so refresh, back/forward and
// shared links all work.
function jobIdFromUrl(): string | null {
  return new URLSearchParams(window.location.search).get('job')
}

export default function App() {
  const [jobId, setJobId] = useState<string | null>(jobIdFromUrl)
  const [listVersion, setListVersion] = useState(0)

  useEffect(() => {
    const onPopState = () => setJobId(jobIdFromUrl())
    window.addEventListener('popstate', onPopState)
    return () => window.removeEventListener('popstate', onPopState)
  }, [])

  function selectJob(id: string | null) {
    if (id === jobId) return
    const url = id ? `?job=${encodeURIComponent(id)}` : window.location.pathname
    window.history.pushState(null, '', url)
    setJobId(id)
  }

  const refreshList = () => setListVersion((v) => v + 1)

  return (
    <div className="app">
      <aside className="sidebar">
        <div className="brand">
          <span className="brand-mark">
            <DatabaseIcon />
          </span>
          <span>
            <span className="brand-name">Text-to-SQL</span>
            <span className="brand-tagline">Ask your data in plain English</span>
          </span>
        </div>

        <button type="button" className="button button-secondary new-question" onClick={() => selectJob(null)}>
          <PlusIcon />
          New question
        </button>

        <p className="sidebar-heading">Recent</p>
        <JobList selectedId={jobId} onSelect={selectJob} version={listVersion} />
      </aside>

      <main className="main">
        {!jobId && (
          <header className="intro">
            <h1>What would you like to know?</h1>
            <p>
              Questions are answered from the <strong>employees</strong> database. Each one is
              turned into SQL by an LLM, validated, checked against security rules and run
              read-only.
            </p>
          </header>
        )}

        <QuestionForm
          showExamples={!jobId}
          onCreated={(job) => {
            selectJob(job.job_id)
            refreshList()
          }}
        />

        {jobId && <JobView key={jobId} jobId={jobId} onFinished={refreshList} />}
      </main>
    </div>
  )
}
