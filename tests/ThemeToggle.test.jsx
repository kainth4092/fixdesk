import React from 'react';
import { render, fireEvent, screen } from '@testing-library/react';
import '@testing-library/jest-dom/extend-expect';
import ThemeToggle from '../frontend/components/ThemeToggle';

describe('ThemeToggle', () => {
  beforeEach(() => {
    // Ensure a clean theme state before each test
    document.documentElement.classList.remove('dark');
    localStorage.removeItem('theme');
  });

  test('shows correct label for light theme and updates after toggle', () => {
    render(<ThemeToggle showLabel={true} />);

    // Initial state should be light (Day Paper)
    const label = screen.getByText('Day Paper');
    expect(label).toBeInTheDocument();
    const button = screen.getByRole('button');
    expect(button).toHaveAttribute('aria-pressed', 'false');

    // Toggle theme
    fireEvent.click(button);

    // After toggle, should be dark (Night Shift)
    const darkLabel = screen.getByText('Night Shift');
    expect(darkLabel).toBeInTheDocument();
    expect(button).toHaveAttribute('aria-pressed', 'true');
  });
});
