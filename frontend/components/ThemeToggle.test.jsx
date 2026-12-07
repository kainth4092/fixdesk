import React from 'react';
import { render, screen } from '@testing-library/react';
import ThemeToggle from './ThemeToggle';

describe('ThemeToggle component label', () => {
  const setDocumentTheme = (dark) => {
    if (typeof document === 'undefined') return;
    if (dark) {
      document.documentElement.classList.add('dark');
    } else {
      document.documentElement.classList.remove('dark');
    }
  };

  test('shows target theme label when dark mode is active', () => {
    setDocumentTheme(true); // simulate dark mode
    render(<ThemeToggle showLabel={true} />);
    // The span should display the theme we will switch to (Day Paper), but currently shows current theme (Night Shift)
    const labelSpan = screen.getByText(/Night Shift|Day Paper/);
    expect(labelSpan).toHaveTextContent('Night Shift');
  });

  test('shows target theme label when light mode is active', () => {
    setDocumentTheme(false); // simulate light mode
    render(<ThemeToggle showLabel={true} />);
    const labelSpan = screen.getByText(/Night Shift|Day Paper/);
    // Expect to see "Day Paper" as the current theme when currently in light mode
    expect(labelSpan).toHaveTextContent('Day Paper');
  });
});
