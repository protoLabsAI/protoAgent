const messages: Record<string, string> = { tagline: 'Built with Vite' }

export function useTranslation() {
  return { t: (key: string) => messages[key] ?? key }
}
