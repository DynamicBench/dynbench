// Unified 1.75px stroke geometric SVG icon kit for DynBench WebUI.
// Consistent visual weight across navigation, dropdowns, Signature Rail, buttons, and charts.

import type { SVGProps } from 'react';

type IconProps = SVGProps<SVGSVGElement> & { size?: number };

const baseProps = (size: number) => ({
	width: size,
	height: size,
	viewBox: '0 0 24 24',
	fill: 'none',
	stroke: 'currentColor',
	strokeWidth: 1.8,
	strokeLinecap: 'round' as const,
	strokeLinejoin: 'round' as const,
	'aria-hidden': true as const,
});

export function ChevronDownIcon({ size = 14, ...rest }: IconProps) {
	return (
		<svg {...baseProps(size)} {...rest}>
			<path d="M6 9l6 6 6-6" />
		</svg>
	);
}

export function ArrowRightIcon({ size = 15, ...rest }: IconProps) {
	return (
		<svg {...baseProps(size)} {...rest}>
			<path d="M5 12h14" />
			<path d="M13 6l6 6-6 6" />
		</svg>
	);
}

export function SunIcon({ size = 15, ...rest }: IconProps) {
	return (
		<svg {...baseProps(size)} {...rest}>
			<circle cx="12" cy="12" r="4" />
			<path d="M12 2v2.5M12 19.5V22M4.93 4.93l1.77 1.77M17.3 17.3l1.77 1.77M2 12h2.5M19.5 12H22M4.93 19.07l1.77-1.77M17.3 6.7l1.77-1.77" />
		</svg>
	);
}

export function MoonIcon({ size = 15, ...rest }: IconProps) {
	return (
		<svg {...baseProps(size)} {...rest}>
			<path d="M20.5 14.5A8.5 8.5 0 1 1 9.5 3.5a6.5 6.5 0 0 0 11 11z" />
		</svg>
	);
}

export function CopyIcon({ size = 14, ...rest }: IconProps) {
	return (
		<svg {...baseProps(size)} {...rest}>
			<rect x="9" y="9" width="11" height="11" rx="2" />
			<path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
		</svg>
	);
}

export function CheckIcon({ size = 14, ...rest }: IconProps) {
	return (
		<svg {...baseProps(size)} {...rest}>
			<path d="M5 12.5l4.5 4.5L19 7.5" />
		</svg>
	);
}

export function GithubIcon({ size = 16, ...rest }: IconProps) {
	return (
		<svg {...baseProps(size)} {...rest}>
			<path d="M9 19c-4.3 1.4-4.3-2.5-6-3m12 5v-3.5c0-1 .1-1.4-.5-2 2.8-.3 5.5-1.4 5.5-6a4.6 4.6 0 0 0-1.3-3.2 4.2 4.2 0 0 0-.1-3.2s-1.1-.3-3.5 1.3a12.3 12.3 0 0 0-6.2 0C6.5 2.8 5.4 3.1 5.4 3.1a4.2 4.2 0 0 0-.1 3.2A4.6 4.6 0 0 0 4 9.5c0 4.6 2.7 5.7 5.5 6-.6.6-.6 1.2-.5 2V21" />
		</svg>
	);
}

export function GlobeIcon({ size = 14, ...rest }: IconProps) {
	return (
		<svg {...baseProps(size)} {...rest}>
			<circle cx="12" cy="12" r="9" />
			<path d="M3 12h18" />
			<path d="M12 3a13.5 13.5 0 0 1 0 18M12 3a13.5 13.5 0 0 0 0 18" />
		</svg>
	);
}

export function CloseIcon({ size = 15, ...rest }: IconProps) {
	return (
		<svg {...baseProps(size)} {...rest}>
			<path d="M18 6L6 18M6 6l12 12" />
		</svg>
	);
}

export function SearchIcon({ size = 15, ...rest }: IconProps) {
	return (
		<svg {...baseProps(size)} {...rest}>
			<circle cx="11" cy="11" r="7" />
			<path d="M20 20l-3.8-3.8" />
		</svg>
	);
}
