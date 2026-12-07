import React from 'react';
import { render, screen } from '@testing-library/react';
import ThemeToggle from '../frontend/components/ThemeToggle';

describe('ThemeToggle accessibility label', () => {
  test('aria-label should indicate switch action (expected behavior)', () => {
    // Ensure light mode (no dark class)
    document.documentElement.classList.remove('dark');
    render(<ThemeToggle showLabel={true} />);
    const button = screen.getByRole('button');
    // The test expects the aria-label to describe the action to switch to dark mode.
    // Current implementation uses a different phrasing, so this test will fail.
    expect(button).toHaveAttribute('aria-label', 'Switch to Night Shift theme');
  });
});
