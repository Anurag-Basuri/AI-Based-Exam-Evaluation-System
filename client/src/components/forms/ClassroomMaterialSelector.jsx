import React, { useEffect, useState } from 'react';
import { BookOpen, CheckSquare, FileText, Loader2, Square, AlertCircle, RefreshCw } from 'lucide-react';
import {
	getTeacherClassroomById,
	getTeacherClassrooms,
	reEmbedClassroomMaterial,
	safeApiCall,
} from '../../services/teacherServices.js';

/**
 * Reusable selector for binding a Classroom and its indexed Study Materials
 * to AI exam generation or manual exam Strict-RAG evaluation.
 */
export default function ClassroomMaterialSelector({
	classroomId = '',
	onClassroomChange,
	selectedMaterials = [],
	onMaterialsChange,
	classrooms: providedClassrooms = null,
	allowUnlinked = false,
	autoSelectCompleted = false,
	disabled = false,
	label = 'Classroom & Study Materials',
	helperText = 'Selected materials anchor AI question generation and Strict-RAG answer grading.',
}) {
	const [classrooms, setClassrooms] = useState(providedClassrooms || []);
	const [loadingClassrooms, setLoadingClassrooms] = useState(!providedClassrooms);
	const [materials, setMaterials] = useState([]);
	const [loadingMaterials, setLoadingMaterials] = useState(false);
	const [loadError, setLoadError] = useState('');
	const [retryingId, setRetryingId] = useState('');

	useEffect(() => {
		if (providedClassrooms) {
			setClassrooms(providedClassrooms);
			setLoadingClassrooms(false);
			return;
		}
		let active = true;
		(async () => {
			try {
				const list = await safeApiCall(getTeacherClassrooms);
				if (active) setClassrooms(Array.isArray(list) ? list : []);
			} catch {
				if (active) setLoadError('Could not load classrooms.');
			} finally {
				if (active) setLoadingClassrooms(false);
			}
		})();
		return () => {
			active = false;
		};
	}, [providedClassrooms]);

	useEffect(() => {
		if (!classroomId) {
			setMaterials([]);
			setLoadError('');
			return;
		}
		let active = true;
		setLoadingMaterials(true);
		setLoadError('');
		(async () => {
			try {
				const detail = await safeApiCall(getTeacherClassroomById, classroomId);
				if (!active) return;
				const mats = Array.isArray(detail?.materials) ? detail.materials : [];
				setMaterials(mats);

				// Auto-select indexed files when requested and current selection belongs to prior classroom
				const validIds = new Set(mats.map(m => String(m._id)));
				const cleanedExisting = selectedMaterials.filter(id => validIds.has(String(id)));
				if (autoSelectCompleted && cleanedExisting.length === 0) {
					const readyIds = mats
						.filter(m => m.embeddingStatus === 'completed')
						.map(m => String(m._id));
					onMaterialsChange?.(readyIds);
				} else if (cleanedExisting.length !== selectedMaterials.length) {
					onMaterialsChange?.(cleanedExisting);
				}
			} catch {
				if (active) {
					setMaterials([]);
					setLoadError('Failed to fetch classroom study materials.');
				}
			} finally {
				if (active) setLoadingMaterials(false);
			}
		})();
		return () => {
			active = false;
		};
		// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [classroomId]);

	const toggleMaterial = id => {
		if (disabled) return;
		const strId = String(id);
		const exists = selectedMaterials.includes(strId);
		const next = exists
			? selectedMaterials.filter(m => m !== strId)
			: [...selectedMaterials, strId];
		onMaterialsChange?.(next);
	};

	const selectAllReady = () => {
		if (disabled) return;
		const ready = materials
			.filter(m => m.embeddingStatus !== 'failed')
			.map(m => String(m._id));
		onMaterialsChange?.(ready);
	};

	const clearAll = () => {
		if (disabled) return;
		onMaterialsChange?.([]);
	};

	const handleReEmbed = async materialId => {
		if (disabled || !classroomId || retryingId) return;
		setRetryingId(materialId);
		setLoadError('');
		setMaterials(prev =>
			prev.map(m => (String(m._id) === materialId ? { ...m, embeddingStatus: 'processing' } : m)),
		);
		try {
			const res = await safeApiCall(reEmbedClassroomMaterial, classroomId, materialId);
			setMaterials(prev =>
				prev.map(m =>
					String(m._id) === materialId
						? {
								...m,
								embeddingStatus: 'completed',
								chunkCount: res?.chunkCount ?? m.chunkCount ?? 0,
						  }
						: m,
				),
			);
			if (autoSelectCompleted && !selectedMaterials.includes(materialId)) {
				onMaterialsChange?.([...selectedMaterials, materialId]);
			}
		} catch (err) {
			setMaterials(prev =>
				prev.map(m => (String(m._id) === materialId ? { ...m, embeddingStatus: 'failed' } : m)),
			);
			setLoadError(err?.message || 'Re-indexing failed. Please try again.');
		} finally {
			setRetryingId('');
		}
	};

	const statusBadge = mat => {
		const st = mat.embeddingStatus || 'pending';
		if (st === 'completed') {
			return (
				<span className="text-[11px] font-bold px-2 py-0.5 rounded-full bg-emerald-500/10 text-emerald-600 dark:text-emerald-400">
					Indexed · {mat.chunkCount || 0} chunks
				</span>
			);
		}
		if (st === 'processing') {
			return (
				<span className="text-[11px] font-bold px-2 py-0.5 rounded-full bg-amber-500/10 text-amber-600 dark:text-amber-400">
					Indexing...
				</span>
			);
		}
		if (st === 'failed') {
			return (
				<span className="text-[11px] font-bold px-2 py-0.5 rounded-full bg-rose-500/10 text-rose-600 dark:text-rose-400">
					Index Failed
				</span>
			);
		}
		return (
			<span className="text-[11px] font-bold px-2 py-0.5 rounded-full bg-gray-500/10 text-gray-500">
				Pending
			</span>
		);
	};

	return (
		<div className="space-y-3">
			<div className="space-y-1.5">
				<label className="text-sm font-bold text-[var(--text)] flex items-center gap-1.5">
					<BookOpen className="w-4 h-4 text-indigo-500" /> {label}
				</label>
				<select
					value={classroomId}
					onChange={e => onClassroomChange?.(e.target.value)}
					disabled={disabled || loadingClassrooms}
					className="w-full bg-[var(--bg-secondary)] border border-[var(--border)] text-[var(--text)] rounded-xl px-4 py-3 outline-none focus:ring-2 focus:ring-indigo-500/50 focus:border-indigo-500 transition-all font-medium disabled:opacity-60"
				>
					{allowUnlinked && (
						<option value="">None (Use model reference answer only)</option>
					)}
					{!allowUnlinked && classrooms.length === 0 && (
						<option value="">No classrooms found</option>
					)}
					{classrooms.map(c => (
						<option key={c._id} value={c._id}>
							{c.name}
						</option>
					))}
				</select>
				{helperText && (
					<p className="text-xs text-[var(--text-muted)] font-medium">{helperText}</p>
				)}
			</div>

			{classroomId && (
				<div className="rounded-xl border border-[var(--border)] bg-[var(--bg-secondary)]/50 p-3.5 space-y-2.5">
					<div className="flex items-center justify-between gap-2">
						<span className="text-xs font-bold uppercase tracking-wider text-[var(--text-muted)]">
							Reference Files ({selectedMaterials.length} selected)
						</span>
						{materials.length > 0 && !loadingMaterials && (
							<div className="flex items-center gap-2 text-xs font-bold">
								<button
									type="button"
									onClick={selectAllReady}
									disabled={disabled}
									className="text-indigo-600 dark:text-indigo-400 hover:underline disabled:opacity-50"
								>
									Select All
								</button>
								<span className="text-[var(--text-muted)]">•</span>
								<button
									type="button"
									onClick={clearAll}
									disabled={disabled}
									className="text-[var(--text-muted)] hover:underline disabled:opacity-50"
								>
									Clear
								</button>
							</div>
						)}
					</div>

					{loadingMaterials ? (
						<div className="flex items-center gap-2 py-3 text-xs font-medium text-[var(--text-muted)]">
							<Loader2 className="w-4 h-4 animate-spin text-indigo-500" />
							Loading study materials...
						</div>
					) : loadError ? (
						<div className="flex items-center gap-2 text-xs text-rose-500 font-medium py-1">
							<AlertCircle className="w-4 h-4 shrink-0" /> {loadError}
						</div>
					) : materials.length === 0 ? (
						<p className="text-xs text-[var(--text-muted)] py-1">
							No materials uploaded in this classroom yet.
						</p>
					) : (
						<div className="space-y-1.5 max-h-48 overflow-y-auto pr-1 custom-scrollbar">
							{materials.map(mat => {
								const id = String(mat._id);
								const checked = selectedMaterials.includes(id);
								const isFailed = mat.embeddingStatus === 'failed';
								const isProcessing = mat.embeddingStatus === 'processing' || retryingId === id;
								const canRetry = !disabled && (isFailed || mat.embeddingStatus === 'pending');
								return (
									<div key={id} className="flex items-center gap-2">
										<button
											type="button"
											disabled={disabled || isFailed || isProcessing}
											onClick={() => toggleMaterial(id)}
											className={`flex-1 min-w-0 flex items-center justify-between gap-3 px-3 py-2 rounded-lg border text-left transition-all ${
												checked
													? 'bg-indigo-500/10 border-indigo-500/50 text-[var(--text)]'
													: 'bg-[var(--surface)] border-[var(--border)] text-[var(--text)] hover:border-indigo-400/50'
											} ${isFailed || isProcessing || disabled ? 'opacity-60 cursor-not-allowed' : 'cursor-pointer'}`}
										>
											<div className="flex items-center gap-2.5 min-w-0">
												{checked ? (
													<CheckSquare className="w-4 h-4 text-indigo-500 shrink-0" />
												) : (
													<Square className="w-4 h-4 text-[var(--text-muted)] shrink-0" />
												)}
												<FileText className="w-3.5 h-3.5 text-[var(--text-muted)] shrink-0" />
												<span className="text-xs font-semibold truncate">
													{mat.title || mat.originalName}
												</span>
											</div>
											<div className="shrink-0">{statusBadge(mat)}</div>
										</button>
										{(canRetry || retryingId === id) && (
											<button
												type="button"
												onClick={() => handleReEmbed(id)}
												disabled={disabled || retryingId === id}
												title="Re-index study material for AI generation"
												className="shrink-0 inline-flex items-center gap-1 px-2.5 py-2 rounded-lg border border-indigo-500/30 bg-indigo-500/10 text-indigo-600 dark:text-indigo-400 hover:bg-indigo-500/20 text-xs font-bold transition-colors disabled:opacity-50"
											>
												<RefreshCw className={`w-3.5 h-3.5 ${retryingId === id ? 'animate-spin' : ''}`} />
												{retryingId === id ? 'Indexing...' : 'Re-index'}
											</button>
										)}
									</div>
								);
							})}
						</div>
					)}

					{allowUnlinked && materials.length > 0 && selectedMaterials.length === 0 && (
						<p className="text-[11px] text-[var(--text-muted)]">
							Leave unchecked to allow Strict-RAG lookup across all indexed files in this classroom.
						</p>
					)}
				</div>
			)}
		</div>
	);
}
