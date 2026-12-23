import { useState } from 'react'
import { useTranslation } from './i18n'

const features = [
  { id: 'fast', title: 'Fast refresh' },
  { id: 'typed', title: 'Typed' },
]

function Badge() {
  return <span className="badge">New</span>
}

function App() {
  const [count, setCount] = useState(0)
  const name = 'Vite'
  const { t } = useTranslation()

  return (
    <>
      <h1>Vite + React</h1>
      <div className="card">
        <button onClick={() => setCount((count) => count + 1)}>
          count is {count}
        </button>
        <p>
          Edit <code>src/App.tsx</code> and save to test HMR
        </p>
      </div>
      <h2>Hello {name}</h2>
      <p className="tagline">{t('tagline')}</p>
      <ul>
        {features.map((feature) => (
          <li key={feature.id}>{feature.title}</li>
        ))}
      </ul>
      <Badge /> <Badge />
      <p className="twice">Same</p><p className="twice">Same</p>
      <p className="read-the-docs">
        Click on the Vite and React logos to learn more
      </p>
    </>
  )
}

export default App
